"""Optional browser QA: live local API, clean PNGs, token retention and archives.

Install development-only Playwright + Chromium and start serve_glyphflow.py first.
No generated fit jobs are submitted. All browser data uses an isolated context.
"""
import argparse
import tempfile

from pathlib import Path
import base64,io,json
from PIL import Image,ImageDraw
import numpy as np
from playwright.sync_api import sync_playwright
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--url',default='http://127.0.0.1:8765',help='Running local workbench origin')
parser.add_argument('--out',type=Path,default=Path(tempfile.mkdtemp(prefix='gf-background-pipeline-')),help='QA artifact directory')
parser.add_argument('--browser-executable',help='Use an existing Chromium/Chrome executable')
args=parser.parse_args()
base_url=args.url.rstrip('/')
root=Path(__file__).resolve().parents[1]
out=args.out.expanduser().resolve();out.mkdir(exist_ok=True,parents=True)
im=Image.new('RGBA',(1803,800),'#faf5e6');d=ImageDraw.Draw(im)
d.rectangle((902,0,1802,799),fill='#c2ddef');d.rectangle((580,180,1220,620),fill='#217448');d.rectangle((700,300,800,400),fill='#faf5e6');im.save(out/'fixture.png')
def decode(value):return Image.open(io.BytesIO(base64.b64decode(value.split(',',1)[1]))).convert('RGBA')
with sync_playwright() as p:
 b=p.chromium.launch(executable_path=args.browser_executable);page=b.new_page(viewport={'width':1440,'height':1000},accept_downloads=True);errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
 assert page.goto(base_url+'/profile.html').status==200
 page.set_input_files('#fileInput',str(out/'fixture.png'));page.wait_for_function('window.PjskRollerBridge.getViewSummary().hasImage')
 capture=lambda:page.evaluate('window.PjskRollerBridge.getRenderedInput()')
 project=lambda:page.evaluate('window.PjskRollerBridge.captureProject()')
 page.click('[data-wb-panel="reference"]');page.click('[data-view="original"]');page.check('#bgSimplify');page.select_option('#bgSeedSource','multiple')
 page.locator('#bgTolerance').fill('0');page.locator('#bgTolerance').dispatch_event('input')
 for col in ['#faf5e6','#c2ddef']:
  page.locator('#bgManualColor').fill(col);page.click('#bgAddColor')
 before=capture();assert before['sourceState']['seedColors']==['#faf5e6','#c2ddef']
 rgba=np.asarray(decode(before['imageData']));assert rgba[50,50,3]==0 and rgba[50,1700,3]==0 and rgba[350,750,3]==255
 page.click('[data-wb-panel="fitting"]');page.locator('#wbForegroundOptions').evaluate('(el)=>el.open=true')
 with page.expect_response(lambda r:r.url.endswith('/api/prepare') and r.request.method=='POST') as response:page.click('#gfPrepare')
 prepared=response.value.json();assert response.value.ok,prepared
 page.wait_for_function('document.querySelector("#gfForegroundImage").naturalWidth===1803')
 foreground=page.locator('#gfForegroundImage').get_attribute('src')
 actual=Image.open(io.BytesIO(page.request.get(base_url+prepared['foregroundUrl']).body())).convert('RGBA');np.testing.assert_array_equal(np.asarray(actual),rgba)
 page.click('[data-wb-panel="reference"]');page.check('#bgShowRemoval')
 assert page.locator('#wbView-source').get_attribute('aria-selected')=='true'
 assert capture()['imageData']==before['imageData'] and capture()['revision']==before['revision']
 assert page.locator('#gfForegroundImage').get_attribute('src')==foreground
 assert '粉色' in page.locator('#wbViewSummary').inner_text()
 with page.expect_download() as downloaded:page.click('#wbDownloadCurrent')
 png=out/'clean-download.png';downloaded.value.save_as(png);np.testing.assert_array_equal(np.asarray(Image.open(png).convert('RGBA')),rgba)
 page.click('[data-wb-panel="fitting"]');page.fill('#gfLayerBudget','43');page.select_option('#gfMaxCombinationPrimitives','7') if page.locator('#gfMaxCombinationPrimitives').evaluate('(e)=>e.tagName')=='SELECT' else page.fill('#gfMaxCombinationPrimitives','7')
 page.click('[data-wb-panel="archive"]');page.fill('#wbArchiveName','多色去背 QA')
 page.click('#wbSaveArchive');page.wait_for_function('document.querySelector("#wbArchiveStatus").textContent.includes("已保存本机存档")')
 with page.expect_download() as downloaded:page.click('#wbExportProject')
 file=out/'project.json';downloaded.value.save_as(file);saved=json.loads(file.read_text());assert saved['editorState']['bgColors']==['#faf5e6','#c2ddef'] and saved['editorState']['bgShowRemoval'] is True
 page.click('[data-wb-panel="reference"]');page.click('#bgClearColors');assert project()['editorState']['bgColors']==[]
 page.click('[data-wb-panel="archive"]');page.locator('.wb-archive-item button').filter(has_text='恢复').first.click();page.wait_for_function('window.PjskRollerBridge.captureProject().editorState.bgColors.length===2')
 assert project()['editorState']['bgShowRemoval'] is True;assert capture()['imageData']==before['imageData']
 saved['fittingState']['gfSeedColor']='#000000';saved['fittingState']['gfSeedMode']='edge';file.write_text(json.dumps(saved,ensure_ascii=False))
 page.set_input_files('#wbImportProject',str(file));page.wait_for_function('document.querySelector("#wbArchiveStatus").textContent.includes("已恢复「project」")')
 assert project()['editorState']['bgColors']==['#faf5e6','#c2ddef'];assert page.locator('#gfSeedMode').input_value()=='color';assert page.locator('#gfSeedColor').input_value()=='#faf5e6';assert page.locator('#gfMaxCombinationPrimitives').input_value()=='7'
 # Tolerance edits change the actual input revision and invalidate the prepared foreground.
 page.click('[data-wb-panel="reference"]');page.locator('#bgTolerance').fill('5');page.locator('#bgTolerance').dispatch_event('input');assert capture()['revision']!=before['revision'];assert page.locator('#gfForegroundImage').get_attribute('src') is None
 page.locator('#bgColorRow').scroll_into_view_if_needed();page.screenshot(path=str(out/'desktop.png'),full_page=True)
 assert not errors,errors
 print(json.dumps({'status':'pass','serverRGBAParity':True,'diagnosticTokenPreserved':True,'cleanPNG':True,'indexedDBRestore':True,'JSONRestore':True,'legacyFirstColorDoesNotOverrideArray':True,'toleranceInvalidates':True,'errors':errors,'artifacts':str(out)},ensure_ascii=False),flush=True)
 b.close()
