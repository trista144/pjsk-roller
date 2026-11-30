#!/usr/bin/env python3
"""Loopback workbench linking pjsk-roller's background UI to GlyphFlow."""
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from urllib.parse import urlsplit,unquote
import argparse,base64,copy,json,math,mimetypes,re,subprocess,sys,uuid,webbrowser
from PIL import Image
import numpy as np
from glyphflow_foreground import prepare_foreground,UPSTREAM_COMMIT
from glyphflow_templates import MAX_PRIMITIVES

ROOT=Path(__file__).resolve().parent
SITE_ROOT=ROOT.parent
ID=re.compile(r'^[a-f0-9]{32}$')
PROGRESS=re.compile(r'拟合(?:混合|文本)层 (\d+)/(\d+)')


def bounded_integer(value,minimum,maximum,label):
    if isinstance(value,bool) or not isinstance(value,int) or not minimum<=value<=maximum:
        raise ValueError(f'{label}需要是{minimum}–{maximum}的整数。')
    return value


class Workbench:
    def __init__(self,storage):
        self.storage=Path(storage).resolve();self.storage.mkdir(parents=True,exist_ok=True)
        self.inputs={};self.jobs={};self.lock=Lock();self.executor=ThreadPoolExecutor(max_workers=1)

    def prepare(self,data):
        image_data=data.get('imageData','')
        if not isinstance(image_data,str) or not re.match(r'^data:image/[a-zA-Z0-9.+-]+;base64,',image_data):
            raise ValueError('需要原始图片的base64数据。')
        try:raw=base64.b64decode(image_data.split(',',1)[1],validate=True)
        except Exception as exc:raise ValueError('图片base64数据无效。') from exc
        if not raw or len(raw)>24_000_000:raise ValueError('图片文件大小需要在24MB以内。')
        remove=data.get('removeBackground',False);crop=data.get('cropForeground',True)
        if not isinstance(remove,bool) or not isinstance(crop,bool):raise ValueError('去背和主体居中选项需要是布尔值。')
        capture_mode=data.get('captureMode','source')
        if capture_mode not in ('source','current-view'):raise ValueError('图片输入方式无效。')
        capture=None
        if capture_mode=='current-view':
            view=data.get('viewMode','original')
            if view not in ('original','mapped','split','pixel'):raise ValueError('当前画面模式无效。')
            revision=bounded_integer(data.get('revision',0),0,2**53-1,'画面版本')
            source_state=data.get('sourceState',{})
            if not isinstance(source_state,dict) or len(json.dumps(source_state,ensure_ascii=False,allow_nan=False))>64000:raise ValueError('画面参数无效或过大。')
            capture={'mode':'current-view','viewMode':view,'revision':revision,'sourceState':source_state,
                     'pixelSource':'browser-clean-artwork','referenceOverlaysIncluded':False}
        token=uuid.uuid4().hex;folder=self.storage/'inputs'/token;folder.mkdir(parents=True)
        source=folder/'source.png';source.write_bytes(raw)
        with Image.open(source) as image:
            if capture is not None and (image.format!='PNG' or image.size!=(1803,800)):
                source.unlink();folder.rmdir()
                raise ValueError('当前画面需为1803×800的PNG快照，请刷新工作台后重试。')
            input_alpha=image.convert('RGBA').getchannel('A').getextrema()[0]<255
        mode=('alpha' if input_alpha else 'none') if capture is not None else 'edge' if remove else 'alpha' if input_alpha else 'none'
        transform={'fit':'contain','zoom':1,'panX':0,'panY':0,'rotate':0,'flip':False} if capture is not None else data.get('transform') or {'fit':'contain'}
        args={'mode':mode,'tolerance':data.get('tolerance',26),'seed_mode':data.get('seedMode','edge'),
              'seed_color':data.get('seedColor','#000000'),'crop_foreground':crop and mode!='none' and capture is None,
              'working_width':240,'transform':transform}
        try:
            canvas,target,metadata,rgba,mask=prepare_foreground(source,1803,800,'#ffffff',**args)
            rgba.save(folder/'foreground.png');rgba.getchannel('A').save(folder/'mask.png')
            record={'source':str(folder/'foreground.png') if capture is not None else str(source),'filename':Path(str(data.get('filename','image'))).name,
                    'args':args,'transparent':mode!='none','metadata':metadata,'folder':str(folder)}
            if capture is not None:
                record['capture']=capture
                (folder/'view-capture.json').write_text(json.dumps(capture,ensure_ascii=False,indent=2))
            (folder/'prepare.json').write_text(json.dumps(record,ensure_ascii=False,indent=2))
            with self.lock:self.inputs[token]=record
        except BaseException:
            for file in folder.iterdir():file.unlink()
            folder.rmdir()
            raise
        return {'token':token,'foregroundUrl':f'/work/{token}/foreground.png','maskUrl':f'/work/{token}/mask.png',
                'foregroundFraction':float(np.asarray(rgba.getchannel('A')).mean()/255),
                'transparent':mode!='none','backgroundLayers':0 if mode!='none' else 1,
                'captureMode':capture_mode,
                'preprocessing':metadata['preprocessing']}

    def generate(self,data):
        token=data.get('token');budget=data.get('totalLayerBudget',150);quality=data.get('quality','detail')
        if not isinstance(token,str) or not ID.fullmatch(token):raise ValueError('前景编号无效，请先预览。')
        with self.lock:prepared=copy.deepcopy(self.inputs.get(token))
        if prepared is None:raise ValueError('前景预览已失效，请重新预览。')
        budget=bounded_integer(budget,1,2000,'总图层预算')
        reserve=bounded_integer(data.get('reserveLayers',10),0,1999,'预留图层数')
        element_limit=data.get('maxDrawableElements')
        if element_limit is not None:
            element_limit=bounded_integer(element_limit,1,1000,'全图构建元素上限')
        combination_limit=bounded_integer(data.get('maxCombinationPrimitives',3),1,MAX_PRIMITIVES,'单个组合构件上限')
        if quality not in ('compact','detail'):raise ValueError('拟合精度无效。')
        engine=data.get('engine','structural')
        if engine not in ('structural','hybrid'):raise ValueError('构建方式无效。')
        contour=data.get('contourTolerance',1.2);similarity=data.get('minTemplateIoU',0.72)
        if isinstance(contour,bool) or not isinstance(contour,(int,float)) or not math.isfinite(contour) or not 0.1<=contour<=6:raise ValueError('轮廓容差需要在0.1–6之间。')
        if isinstance(similarity,bool) or not isinstance(similarity,(int,float)) or not math.isfinite(similarity) or not 0.4<=similarity<=0.98:raise ValueError('组合重合度需要在0.4–0.98之间。')
        background=0 if prepared['transparent'] else 1
        available=budget-background-reserve
        if available<1:
            raise ValueError(f'总预算扣除{background}层背景和{reserve}层预留后，至少需要1个可绘制元素；请增加预算或减少预留。')
        ceiling=min(available,element_limit if element_limit is not None else 1000,1000)
        checkpoints=sorted(set(min(ceiling,value) for value in ([40,80,ceiling] if ceiling<=150 else [80,150,ceiling])))
        settings={'maxTextLayers':min(20,ceiling),'shapeWarmupLayers':min(24,ceiling//3),
                  'contourStrength':1.5 if engine=='structural' else 0.0}
        if quality=='detail':
            settings.update(maxTextLayers=min(80,max(1,ceiling//3)),layerPenalty=0.00002,minRelativeGain=0.000005,
                            pruneRelativeTolerance=0.0005,refinementPasses=1)
        config={'schemaVersion':'2.0','engine':engine,'canvas':{'background':'#ffffff','transparentBackground':prepared['transparent']},
                'constraints':{'totalLayerBudget':budget,'backgroundLayers':background,'reserveLayers':reserve},
                'solver':{'workingWidth':240,'candidates':300 if quality=='detail' else 160,'checkpoints':checkpoints},
                'hybridSettings':settings,
                'vectorSettings':{'contourTolerance':contour,'curveTolerance':min(20,contour*1.25)},
                'compositionSettings':{'maxProgramLayers':combination_limit,'templateSettings':{'compileMinIoU':similarity,'maxPrimitives':combination_limit}},
                'preprocessing':{'backgroundMode':prepared['args']['mode'],'tolerance':prepared['args']['tolerance'],
                    'seedMode':prepared['args']['seed_mode'],'seedColor':prepared['args']['seed_color'],
                    'cropForeground':prepared['args']['crop_foreground'],'transform':prepared['args']['transform'],
                    'transparentOutput':prepared['transparent']}}
        job_id=uuid.uuid4().hex;folder=self.storage/'jobs'/job_id;folder.mkdir(parents=True)
        config_path=folder/'config.json';config_path.write_text(json.dumps(config,ensure_ascii=False,indent=2))
        if prepared.get('capture'):
            (folder/'view-capture.json').write_text(json.dumps(prepared['capture'],ensure_ascii=False,indent=2))
        limits={'totalLayerBudget':budget,'backgroundLayers':background,'reserveLayers':reserve,
                'requestedMaxDrawableElements':element_limit,'maxDrawableElements':ceiling,
                'maxCombinationPrimitives':combination_limit}
        (folder/'requested-limits.json').write_text(json.dumps(limits,ensure_ascii=False,indent=2))
        job={'status':'queued','progress':{'layer':0,'total':ceiling,'message':'等待本机拟合'},'folder':folder,
             'output':folder/'result','cancel':False,'process':None,'error':None,'limits':limits,
             'sourceKind':'current-view' if prepared.get('capture') else 'file'}
        with self.lock:
            self.jobs[job_id]=job
            job['future']=self.executor.submit(self._run,job_id,prepared['source'],config_path)
        return {'jobId':job_id,'limits':limits}

    def _run(self,job_id,source,config):
        with self.lock:
            job=self.jobs[job_id]
            if job['cancel']:job['status']='cancelled';return
            job['status']='running'
            command=[sys.executable,str(ROOT/'glyphflow.py'),'generate','--input',source,'--output',str(job['output']),
                     '--profile','pjsk-structural','--config',str(config)]
            if job.get('sourceKind')=='current-view':command+=['--source-kind','current-view']
            try:
                process=subprocess.Popen(command,cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                                         text=True,encoding='utf-8',bufsize=1)
            except OSError as exc:
                job['status']='failed';job['error']=str(exc);return
            job['process']=process
        last_lines=[]
        try:
            for line in process.stdout:
                line=line.rstrip();last_lines.append(line);last_lines=last_lines[-12:]
                match=PROGRESS.search(line)
                with self.lock:
                    job['progress']['message']=line[-500:]
                    if match:job['progress'].update(layer=int(match[1]),total=int(match[2]))
            code=process.wait()
            with self.lock:
                if job['cancel']:job['status']='cancelled'
                elif code==0 and (job['output']/'preview.html').is_file():
                    if (job['folder']/'view-capture.json').is_file():
                        (job['output']/'view-capture.json').write_bytes((job['folder']/'view-capture.json').read_bytes())
                    job['status']='complete'
                else:job['status']='failed';job['error']='\n'.join(last_lines)[-3000:] or f'拟合程序退出码：{code}'
        except Exception as exc:
            process.terminate();process.wait(timeout=10)
            with self.lock:job['status']='failed';job['error']=str(exc)
        finally:
            with self.lock:job['process']=None

    def status(self,job_id):
        with self.lock:
            job=self.jobs.get(job_id)
            if job is None:raise KeyError('没有这个拟合任务。')
            result={'status':job['status'],'progress':dict(job['progress']),'limits':dict(job['limits'])}
            if job['error']:result['error']=job['error']
            if job['status']=='complete':result['previewUrl']=f'/results/{job_id}/result/preview.html'
            return result

    def cancel(self,job_id):
        with self.lock:
            job=self.jobs.get(job_id)
            if job is None:raise KeyError('没有这个拟合任务。')
            if job['status'] in ('complete','failed','cancelled'):return {'status':job['status']}
            job['cancel']=True
            if job['process'] is not None:job['process'].terminate()
            elif job['future'].cancel():job['status']='cancelled'
        return self.status(job_id)

    def close(self):
        for job_id in list(self.jobs):self.cancel(job_id)
        self.executor.shutdown(wait=True,cancel_futures=True)


def handler_for(workbench):
    class Handler(BaseHTTPRequestHandler):
        server_version='GlyphFlowLocal/4.3'
        def log_message(self,format,*args):pass
        def json_response(self,status,data):
            raw=json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
            self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)))
            self.end_headers();self.wfile.write(raw)
        def do_POST(self):
            try:
                origin=self.headers.get('Origin')
                if origin and origin not in (f'http://{self.headers.get("Host")}',):
                    raise ValueError('请从当前本机页面发起请求。')
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=34_000_000:raise ValueError('请求大小无效或图片过大。')
                data=json.loads(self.rfile.read(length))
                if not isinstance(data,dict):raise ValueError('请求需要JSON对象。')
                path=urlsplit(self.path).path
                if path=='/api/prepare':result=workbench.prepare(data)
                elif path=='/api/generate':result=workbench.generate(data)
                else:
                    match=re.fullmatch(r'/api/jobs/([a-f0-9]{32})/cancel',path)
                    if not match:self.json_response(404,{'error':'接口不存在。'});return
                    result=workbench.cancel(match[1])
                self.json_response(200,result)
            except (ValueError,OSError,KeyError,TypeError) as exc:self.json_response(400,{'error':str(exc)})
        def do_GET(self):
            path=unquote(urlsplit(self.path).path)
            if path=='/api/health':self.json_response(200,{'ready':True,'upstreamCommit':UPSTREAM_COMMIT});return
            match=re.fullmatch(r'/api/jobs/([a-f0-9]{32})',path)
            if match:
                try:self.json_response(200,workbench.status(match[1]))
                except KeyError as exc:self.json_response(404,{'error':str(exc)})
                return
            if path in ('/','/profile.html'):file=SITE_ROOT/'profile.html'
            elif path=='/glyphflow-bridge.js':file=SITE_ROOT/'glyphflow-bridge.js'
            elif path=='/glyphflow-workspace.js':file=SITE_ROOT/'glyphflow-workspace.js'
            elif path=='/glyphflow-background.js':file=SITE_ROOT/'glyphflow-background.js'
            elif path=='/composition-atlas.html':file=SITE_ROOT/'composition-atlas.html'
            elif path.startswith('/reviews/'):
                base=(ROOT/'runs/reviews').resolve()
                file=(base/path[len('/reviews/'):]).resolve()
                if not file.is_relative_to(base):self.json_response(404,{'error':'文件不存在。'});return
                if file.is_dir():file=file/'index.html'
            elif path in ('/index.html','/draw.html','/quiz.html'):
                self.send_response(302);self.send_header('Location','https://pjsk-playbox.pages.dev'+path);self.end_headers();return
            else:
                match=re.fullmatch(r'/(work|results)/([a-f0-9]{32})/(.+)',path)
                if not match:self.json_response(404,{'error':'文件不存在。'});return
                base=workbench.storage/('inputs' if match[1]=='work' else 'jobs')/match[2]
                file=(base/match[3]).resolve()
                if not file.is_relative_to(base.resolve()):self.json_response(404,{'error':'文件不存在。'});return
            if not file.is_file():self.json_response(404,{'error':'文件不存在。'});return
            raw=file.read_bytes();mime=mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
            self.send_response(200);self.send_header('Content-Type',mime+'; charset=utf-8' if mime.startswith('text/') or mime.endswith('javascript') else mime)
            self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)))
            self.end_headers();self.wfile.write(raw)
    return Handler


def main():
    parser=argparse.ArgumentParser(description='在本机打开带去背景与多层拟合的PJSK名片页。')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--storage',default=str(ROOT/'runs/local-workbench'))
    parser.add_argument('--open',action='store_true',help='启动后用系统浏览器打开')
    args=parser.parse_args()
    workbench=Workbench(args.storage);server=ThreadingHTTPServer(('127.0.0.1',args.port),handler_for(workbench))
    server.daemon_threads=True
    url=f'http://127.0.0.1:{server.server_port}/profile.html';print(f'GlyphFlow 本机工作台：{url}\n按 Ctrl+C 停止。',flush=True)
    if args.open:webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close();workbench.close()


if __name__=='__main__':main()
