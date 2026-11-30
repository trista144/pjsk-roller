#!/usr/bin/env python3
"""Versioned image → mixed geometric/text composition → review bundle."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
VERSION = '4.3.0'
PROFILES = ('pjsk-structural', 'pjsk-hybrid', 'pjsk-trial', 'concept')
HYBRID_DEFAULTS = {'minShapeSize':52, 'minGlyphHeight':18, 'maxTextLayers':24, 'shapeWarmupLayers':24,
                   'minRelativeGain':0.00015, 'layerPenalty':0.00025, 'pruneRelativeTolerance':0.002, 'refinementPasses':2,'contourStrength':0.0}
PREPROCESS_DEFAULTS={'backgroundMode':'none','tolerance':26,'seedMode':'edge','seedColor':'#000000',
                     'cropForeground':False,'transparentOutput':True,'backgroundWeight':0.0,
                     'spillPenalty':0.35,'maskPath':None,'transform':None}
VECTOR_DEFAULTS={'paletteSize':12,'contourTolerance':1.2,'curveTolerance':1.5,'minRegionArea':3,'maxRegions':128,'maxSegments':256}
COMPOSITION_DEFAULTS={'maxRegions':16,'programsPerRegion':3,'maxProgramLayers':12,'seedLayerFraction':0.65,
                      'subdivisionDepth':2,'minPieceArea':6,'templateSettings':{
                          'analysisMaxSide':64,'optimizationPasses':2,'maxCandidates':6,'boundaryWeight':0.12,
                          'complexityWeight':0.008,'compileMinIoU':0.72,'beamWidth':4,'maxPrimitives':3,'glyphTrials':32}}


def load_json(path):
    path = Path(path)
    if path.stat().st_size > 10_000_000:
        raise ValueError('JSON 文件超过 10 MB。')
    def reject_constant(value):
        raise ValueError(f'JSON 不允许非有限数字：{value}')
    return json.loads(path.read_text(encoding='utf-8-sig'), parse_constant=reject_constant)


def merge_config(base, overrides, prefix=''):
    if not isinstance(overrides, dict):
        raise ValueError('配置必须是 JSON 对象。')
    for key, value in overrides.items():
        if key not in base:
            raise ValueError(f'未知配置项：{prefix}{key}')
        if isinstance(base[key], dict):
            merge_config(base[key], value, f'{prefix}{key}.')
        else:
            base[key] = copy.deepcopy(value)
    return base


def integer(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'{label} 必须是 {low}–{high} 的整数。')
    return value


def validate_config(config):
    if config['schemaVersion'] not in ('1.0', '2.0'):
        raise ValueError('仅支持配置 schemaVersion="1.0" 或 "2.0"。')
    engine=config.get('engine','glyph')
    if engine not in ('glyph','hybrid','structural'):
        raise ValueError('engine 需要是 glyph、hybrid 或 structural。')
    if engine in ('hybrid','structural') and config['schemaVersion']!='2.0':
        raise ValueError('混合图形引擎需要 schemaVersion="2.0"。')
    canvas, limits, solver = config['canvas'], config['constraints'], config['solver']
    pre=config.get('preprocessing',PREPROCESS_DEFAULTS)
    if pre['backgroundMode'] not in ('none','alpha','edge'):
        raise ValueError('backgroundMode 需要是 none、alpha 或 edge。')
    if pre['backgroundMode']!='none' and engine not in ('hybrid','structural'):
        raise ValueError('前景拟合需要 pjsk-hybrid 混合引擎。')
    integer(pre['tolerance'],0,255,'preprocessing.tolerance')
    if pre['seedMode'] not in ('edge','color'):
        raise ValueError('seedMode 需要是 edge 或 color。')
    if not all(isinstance(pre[key],bool) for key in ('cropForeground','transparentOutput')):
        raise ValueError('cropForeground 和 transparentOutput 需要是布尔值。')
    for key in ('backgroundWeight','spillPenalty'):
        val=pre[key]
        minimum=0.2 if key=='spillPenalty' else 0
        if isinstance(val,bool) or not isinstance(val,(int,float)) or not math.isfinite(val) or not minimum<=val<=1:
            raise ValueError(f'preprocessing.{key} 需要是{minimum}–1的有限数值。')
    integer(canvas['width'], 64, 4096, 'canvas.width')
    integer(canvas['height'], 64, 4096, 'canvas.height')
    if canvas['width'] * canvas['height'] > 8_500_000:
        raise ValueError('输出画布最多 850 万像素。')
    from PIL import ImageColor
    rgb = ImageColor.getrgb(canvas['background'])
    if len(rgb) != 3:
        raise ValueError('背景应为不含透明度的 RGB 颜色。')
    canvas['background'] = '#' + ''.join(f'{channel:02x}' for channel in rgb)
    if canvas['fit'] not in ('contain', 'cover'):
        raise ValueError('canvas.fit 仅支持 contain 或 cover。')
    integer(limits['totalLayerBudget'], 1, 2000, 'constraints.totalLayerBudget')
    integer(limits['backgroundLayers'], 0, 1, 'constraints.backgroundLayers')
    if canvas.get('transparentBackground',False) and limits['backgroundLayers']!=0:
        raise ValueError('透明输出不绘制背景层，backgroundLayers 应为0。')
    integer(limits['reserveLayers'], 0, 1999, 'constraints.reserveLayers')
    integer(limits['textLimit'], 10, 60, 'constraints.textLimit')
    integer(limits['maxGlyphHeight'], 4, 2048, 'constraints.maxGlyphHeight')
    available = limits['totalLayerBudget'] - limits['backgroundLayers'] - limits['reserveLayers']
    if available < 1:
        raise ValueError('总层数扣除背景与预留后，至少需要 1 个文本层。')
    integer(solver['workingWidth'], 96, 768, 'solver.workingWidth')
    if round(solver['workingWidth'] * canvas['height'] / canvas['width']) > 768:
        raise ValueError('工作图高度超过 768；请降低 workingWidth 或调整画布。')
    integer(solver['candidates'], 20, 5000, 'solver.candidates')
    integer(solver['seed'], 0, 2**32-1, 'solver.seed')
    integer(solver['paletteSize'], 2, 64, 'solver.paletteSize')
    angles = solver['angles']
    if not isinstance(angles, list) or not 1 <= len(angles) <= 72:
        raise ValueError('solver.angles 需要 1–72 个角度。')
    if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) for v in angles):
        raise ValueError('角度必须是有限数值。')
    solver['angles'] = sorted(set(float(v) % 360 for v in angles))
    checkpoints = solver['checkpoints']
    if not isinstance(checkpoints, list) or not checkpoints or len(checkpoints) > 10:
        raise ValueError('checkpoints 需要 1–10 个文本层上限。')
    for checkpoint in checkpoints:
        integer(checkpoint, 1, min(available, 1000), '可绘制层上限（总层数减背景与预留，最多1000）')
    solver['checkpoints'] = sorted(set(checkpoints))
    glyphs = config['glyphs']
    minimum_glyphs=0 if engine in ('hybrid','structural') and config.get('hybridSettings',{}).get('maxTextLayers')==0 else 1
    if not isinstance(glyphs, list) or not minimum_glyphs <= len(glyphs) <= 48:
        raise ValueError('glyphs 需要1–48个字符组；关闭文本层时可为空。')
    for glyph in glyphs:
        if not isinstance(glyph, str) or not glyph or glyph.isspace() or any(ord(c) < 32 for c in glyph):
            raise ValueError('字符组不能为空白或包含控制字符。')
        units = len(glyph.encode('utf-16-le')) // 2
        if max(len(glyph), units) + 9 > limits['textLimit']:
            raise ValueError('字符组加上颜色标签后超过 textLimit。')
    regions = config['importanceRegions']
    if not isinstance(regions, list) or len(regions) > 32:
        raise ValueError('importanceRegions 最多 32 个区域。')
    for region in regions:
        if not isinstance(region, dict) or set(region) != {'x', 'y', 'w', 'h', 'weight'}:
            raise ValueError('每个重点区域需要 x/y/w/h/weight。')
        if any(not isinstance(v, (float, int)) or isinstance(v, bool) or not math.isfinite(v) for v in region.values()):
            raise ValueError('重点区域参数必须是有限数值。')
        if not (0 <= region['x'] < 1 and 0 <= region['y'] < 1 and 0 < region['w'] <= 1-region['x']+1e-9 and 0 < region['h'] <= 1-region['y']+1e-9 and 1 <= region['weight'] <= 20):
            raise ValueError('重点区域使用 0–1 的画布坐标，weight 取 1–20。')
    settings=config.get('hybridSettings',{})
    if engine in ('hybrid','structural'):
        if isinstance(settings,dict):settings.setdefault('contourStrength',1.5 if engine=='structural' else 0.0)
        if not isinstance(settings,dict) or set(settings)!=set(HYBRID_DEFAULTS):
            raise ValueError('hybridSettings 需要使用所选预设的完整参数结构。')
        for key in ('minShapeSize','minGlyphHeight'):
            integer(settings[key],4,2048,f'hybridSettings.{key}')
        if settings['minGlyphHeight']>limits['maxGlyphHeight']:
            raise ValueError('minGlyphHeight 不能超过 maxGlyphHeight。')
        for key in ('maxTextLayers','shapeWarmupLayers'):
            integer(settings[key],0,1000,f'hybridSettings.{key}')
        integer(settings['refinementPasses'],0,4,'hybridSettings.refinementPasses')
        for key in ('minRelativeGain','layerPenalty','pruneRelativeTolerance'):
            v=settings[key]
            if isinstance(v,bool) or not isinstance(v,(float,int)) or not math.isfinite(v) or not 0<=v<=0.1:
                raise ValueError(f'hybridSettings.{key} 需要是0–0.1的有限数值。')
        contour=settings['contourStrength']
        if isinstance(contour,bool) or not isinstance(contour,(float,int)) or not math.isfinite(contour) or not 0<=contour<=10:
            raise ValueError('hybridSettings.contourStrength 需要是0–10的有限数值。')
    if engine=='structural':
        from glyphflow_vector import _settings as vector_settings
        from glyphflow_templates import _settings as template_settings
        config['vectorSettings']=vector_settings(config['vectorSettings'])
        config['vectorSettings']['paletteSize']=solver['paletteSize']
        comp=config['compositionSettings']
        if not isinstance(comp,dict) or set(comp)!=set(COMPOSITION_DEFAULTS):
            raise ValueError('compositionSettings 参数结构无效。')
        for key,low,high in [('maxRegions',1,64),('programsPerRegion',1,10),('maxProgramLayers',1,64),('subdivisionDepth',0,3),('minPieceArea',1,10000)]:
            integer(comp[key],low,high,f'compositionSettings.{key}')
        fraction=comp['seedLayerFraction']
        if isinstance(fraction,bool) or not isinstance(fraction,(int,float)) or not math.isfinite(fraction) or not 0<=fraction<=1:
            raise ValueError('seedLayerFraction 需要在0–1之间。')
        comp['templateSettings']=template_settings(comp['templateSettings'])
    # This pipeline cannot observe the game; a config cannot grant verification.
    if config['gameCalibration']['status'] != 'unverified':
        raise ValueError('生成流程只输出 unverified；实机校准结果请另存记录。')
    return config


def config_for(args):
    config = load_json(ROOT/'profiles'/f'{args.profile}.json')
    config.setdefault('engine','glyph')
    config.setdefault('hybridSettings',copy.deepcopy(HYBRID_DEFAULTS))
    config['hybridSettings'].setdefault('contourStrength',1.5 if config['engine']=='structural' else 0.0)
    config.setdefault('preprocessing',copy.deepcopy(PREPROCESS_DEFAULTS))
    config.setdefault('vectorSettings',copy.deepcopy(VECTOR_DEFAULTS))
    config.setdefault('compositionSettings',copy.deepcopy(COMPOSITION_DEFAULTS))
    config['canvas'].setdefault('transparentBackground',False)
    if args.config:
        merge_config(config, load_json(args.config))
    for flag, key in [('working_width', 'workingWidth'), ('candidates', 'candidates'), ('seed', 'seed')]:
        if getattr(args, flag, None) is not None:
            config['solver'][key] = getattr(args, flag)
    if args.layers:
        try:
            config['solver']['checkpoints'] = [int(v.strip()) for v in args.layers.split(',')]
        except ValueError as exc:
            raise ValueError('--layers 应为逗号分隔的整数，例如 40,80,139。') from exc
    if args.fit:
        config['canvas']['fit'] = args.fit
    pre=config['preprocessing']
    if getattr(args,'foreground',None) is not None:pre['backgroundMode']=args.foreground
    if getattr(args,'bg_tolerance',None) is not None:pre['tolerance']=args.bg_tolerance
    if getattr(args,'bg_seed_color',None) is not None:
        pre['seedMode']='color';pre['seedColor']=args.bg_seed_color
    if getattr(args,'crop_foreground',None):pre['cropForeground']=True
    if getattr(args,'mask',None):
        pre['maskPath']=str(Path(args.mask).expanduser().resolve(strict=True))
        if pre['backgroundMode']=='none':pre['backgroundMode']='alpha'
    if getattr(args,'opaque_background',False):pre['transparentOutput']=False
    if pre['backgroundMode']!='none':
        config['canvas']['transparentBackground']=pre['transparentOutput']
        config['constraints']['backgroundLayers']=0 if pre['transparentOutput'] else 1
    return validate_config(config)


def write_preview(output, scenes, font_bytes):
    import base64
    from glyphflow_export import _subset_font
    template = (ROOT/'glyphflow-preview.template.html').read_text()
    # Pruning may remove a letter from the final stage that an earlier stage
    # still uses, so the viewer embeds the union, not just the final subset.
    all_glyphs=''.join(layer.get('glyph','') for scene in scenes for layer in scene['layers'])
    font_bytes=_subset_font(font_bytes,all_glyphs)[0]
    data = json.dumps(scenes, ensure_ascii=False, separators=(',', ':'), allow_nan=False).replace('<', '\\u003c')
    preview = template.replace('__SCENES__', data).replace('__FONT__', base64.b64encode(font_bytes).decode())
    (output/'preview.html').write_text(preview)


def generate(args):
    from glyphflow_core import load_target, fit_glyphs
    from glyphflow_export import export_bundle
    from PIL import __version__ as pillow_version
    import numpy
    import fontTools
    config = config_for(args)
    source = Path(args.input).expanduser().resolve(strict=True)
    output = Path(args.output).expanduser().resolve()
    if not source.is_file():
        raise ValueError('--input 需要图片文件。')
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError('输出目录已存在且非空；请使用新的目录，现有结果不会被覆盖。')
    font = Path(args.font).expanduser().resolve(strict=True) if args.font else ROOT/'assets/DejaVuSans.ttf'
    if args.font and not args.font_license:
        raise ValueError('自定义字体请同时用 --font-license 指定随产物保存的许可文本。')
    license_path = Path(args.font_license).expanduser().resolve(strict=True) if args.font_license else ROOT/'assets/LICENSE_DEJAVU'
    if not font.is_file() or not license_path.is_file():
        raise ValueError('字体和许可路径需要是文件。')
    canvas, solver, limits = config['canvas'], config['solver'], config['constraints']
    from glyphflow_foreground import prepare_foreground
    pre=config['preprocessing']
    transform=pre['transform'] or {'fit':canvas['fit']}
    target_image,target,metadata,foreground_image,foreground_mask=prepare_foreground(source,
        canvas['width'],canvas['height'],canvas['background'],mode=pre['backgroundMode'],
        tolerance=pre['tolerance'],seed_mode=pre['seedMode'],seed_color=pre['seedColor'],
        crop_foreground=pre['cropForeground'],working_width=solver['workingWidth'],
        transform=transform,mask_path=pre['maskPath'])
    metadata.update({'sourceKind':args.source_kind, 'sourceName':source.name, 'sourceSha256':hashlib.sha256(source.read_bytes()).hexdigest()})
    metadata.pop('sourceSHA256',None)
    metadata['sourceProvenance'] = ('Hand-drawn reference, not an original upload.' if args.source_kind == 'manual-reference' else
        'Browser-rendered current canvas; image placement, colour mode and foreground treatment are baked into source pixels.' if args.source_kind == 'current-view' else
        'Local raster supplied with --input; original-upload provenance not inferred.')
    source_font_sha = hashlib.sha256(font.read_bytes()).hexdigest()
    run_id = hashlib.sha256(json.dumps({'config':config, 'source':metadata['sourceSha256'], 'font':source_font_sha},sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:16]
    hybrid=config['engine'] in ('hybrid','structural')
    structural=config['engine']=='structural'
    print(f"读取图片：{source.name} → {canvas['width']}×{canvas['height']}；{'图形+文本' if hybrid else '文本'}层上限 {solver['checkpoints']}；游戏状态：未校准",flush=True)
    previous_progress = -1
    def progress(event):
        nonlocal previous_progress
        if event.get('stage') and event.get('message'):
            print(event['message'],flush=True)
        index = int(event['layer'])
        if index == 1 or index//20 != previous_progress//20 or index == solver['checkpoints'][-1]:
            print(f"拟合{'混合' if hybrid else '文本'}层 {index}/{solver['checkpoints'][-1]}",flush=True)
            previous_progress = index
    fit=fit_glyphs
    fit_options={}
    palette=solver['paletteSize']
    if hybrid:
        from glyphflow_hybrid import fit_hybrid,extract_hybrid_palette
        fit=fit_hybrid
        fit_options['settings']=config['hybridSettings']
        if structural:
            from glyphflow_structural import fit_structural
            fit=fit_structural
            fit_options.update(vector_settings=config['vectorSettings'],composition_settings=config['compositionSettings'])
        # Sample colors before the search raster is downsampled: thin eye lines
        # otherwise become blended pixels and disappear from the color set.
        palette_image=numpy.asarray(target_image)
        if foreground_mask is not None:
            rgba=numpy.asarray(foreground_image)
            # Very low-alpha bicubic edge pixels may contain unstable
            # unpremultiplied RGB. Sample the relatively opaque foreground.
            alpha_threshold=max(1,float(rgba[:,:,3].max())*0.5)
            palette_image=rgba[:,:,:3][rgba[:,:,3]>=alpha_threshold].reshape(-1,1,3)
            fit_options.update(foreground_mask=foreground_mask,background_weight=pre['backgroundWeight'],spill_penalty=pre['spillPenalty'])
        palette=extract_hybrid_palette(palette_image,solver['paletteSize'])
    snapshots = fit(target, font, config['glyphs'], solver['checkpoints'], seed=solver['seed'], candidates=solver['candidates'], max_glyph_height=limits['maxGlyphHeight'], canvas_width=canvas['width'], canvas_height=canvas['height'], importance_regions=config['importanceRegions'], palette=palette, background=canvas['background'], angles=solver['angles'], progress=progress,**fit_options)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f'.{output.name}-staging-', dir=output.parent))
    try:
        target_image.save(temporary/'target.png')
        if structural:
            from glyphflow_vector import write_vector_artifacts
            write_vector_artifacts(fit.last_ir,temporary)
            (temporary/'structural-report.json').write_text(json.dumps(fit.last_report,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
            (temporary/'composition-programs.json').write_text(json.dumps(getattr(fit,'last_programs',[]),ensure_ascii=False,indent=2,allow_nan=False)+'\n')
            (temporary/'curve-guides.json').write_text(json.dumps(getattr(fit,'last_geometry_guides',{}),ensure_ascii=False,indent=2,allow_nan=False)+'\n')
        if foreground_mask is not None:
            foreground_image.save(temporary/'foreground.png')
            foreground_image.getchannel('A').save(temporary/'foreground-mask.png')
        scenes = []
        for checkpoint in solver['checkpoints']:
            layers = snapshots[checkpoint]
            scene = {'schemaVersion':'2.0' if hybrid else '1.0', 'workflowVersion':VERSION, 'runId':run_id, 'profile':config['name'],
                'canvas':canvas, 'target':metadata, 'font':{'family':'GlyphFlowPreview', 'sourceName':font.name, 'sourceSha256':source_font_sha, 'license':license_path.name},
                'constraints':limits, 'layers':layers,
                'preprocessing':metadata.get('preprocessing',{'mode':'none'}),
                'gameCalibration':config['gameCalibration'], 'metrics':{},
                'reproducibility':{'seed':solver['seed'], 'workingWidth':solver['workingWidth'], 'pillow':pillow_version,'numpy':numpy.__version__,'fonttools':fontTools.__version__}}
            scene['requestedDrawableLayers' if hybrid else 'requestedTextLayers']=checkpoint
            if hybrid:
                scene['constraints']={**limits,'minShapeSize':config['hybridSettings']['minShapeSize'],'maxTextLayers':config['hybridSettings']['maxTextLayers']}
                scene['optimization']=copy.deepcopy(getattr(fit,'last_stats',{}).get(checkpoint,{}))
                if structural:
                    scene['structuralAnalysis']=copy.deepcopy(getattr(fit,'last_report',{}).get(checkpoint,{}))
            destination = temporary if checkpoint == solver['checkpoints'][-1] else temporary/'stages'/f'{"mixed" if hybrid else "text"}-{checkpoint:04d}'
            artifacts=export_bundle(scene, font, destination, font_license_path=license_path)
            if 'preview.png' not in artifacts:
                raise ValueError('真实字体 PNG 重放未完成；请查看输入字体与画布尺寸。输出没有发布。')
            viewer_scene=load_json(destination/'scene.json')
            viewer_scene['artifactBase']=Path(os.path.relpath(destination,temporary)).as_posix()
            if structural:viewer_scene['analysisBase']='.'
            scenes.append(viewer_scene)
        (temporary/'effective-config.json').write_text(json.dumps(config,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
        write_preview(temporary,scenes,font.read_bytes())
        # The destination is new or empty. A concurrent nonempty destination
        # makes rename fail; it is never recursively deleted or overwritten.
        os.replace(temporary, output)
    except BaseException:
        shutil.rmtree(temporary,ignore_errors=True)
        raise
    print(f"完成：{output}\n预览：{output/'preview.html'}\n数据与检查：scene.json / report.json",flush=True)
    return 0


def check(args):
    from glyphflow_export import validate_scene
    report = validate_scene(load_json(args.scene))
    print(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False))
    return 0 if report['valid'] else 1


def parser():
    cli=argparse.ArgumentParser(description='GlyphFlow：用基础图形与可旋转文本框拟合图片，输出样稿与摆放参考。')
    cli.add_argument('--version',action='version',version=VERSION)
    sub=cli.add_subparsers(dest='command',required=True)
    build=sub.add_parser('generate',help='读取真实图片，生成新的输出目录')
    build.add_argument('--input',required=True,help='PNG/JPG/WebP 等本地图片')
    build.add_argument('--output',required=True,help='新的或空的输出目录；不覆盖已有结果')
    build.add_argument('--profile',choices=PROFILES,default='pjsk-structural')
    build.add_argument('--config',help='叠加到所选预设的 JSON 配置')
    build.add_argument('--layers',help='图形与文本合计上限，例如 40,80,120；纯文本预设中为文本层上限')
    build.add_argument('--working-width',type=int,help='工作图宽度，默认360')
    build.add_argument('--candidates',type=int,help='每层搜索候选数，由预设决定；混合默认900')
    build.add_argument('--seed',type=int,help='固定随机种子')
    build.add_argument('--fit',choices=('contain','cover'))
    build.add_argument('--font',help='自定义字体 TTF/OTF')
    build.add_argument('--font-license',help='自定义字体许可文本')
    build.add_argument('--source-kind',choices=('file','manual-reference','current-view'),default='file',help='记录输入来源，手工轮廓应选 manual-reference')
    build.add_argument('--foreground',choices=('none','alpha','edge'),default=None,help='保留原图、使用已有透明度，或沿用GitHub边缘泛洪去背')
    build.add_argument('--remove-background',dest='foreground',action='store_const',const='edge',help='先去背景再拟合（同 --foreground edge）')
    build.add_argument('--bg-tolerance',type=int,help='去背RGB通道容差，默认26')
    build.add_argument('--bg-seed-color',help='仅从边缘删除此颜色，例 #000000；不用多色自动种子')
    build.add_argument('--crop-foreground',action='store_true',help='去背后将前景外接框居中放大')
    build.add_argument('--mask',help='使用与原图对齐的灰度前景遮罩')
    build.add_argument('--opaque-background',action='store_true',help='前景拟合后另加1个不透明背景层')
    build.set_defaults(handler=generate)
    validate=sub.add_parser('validate',help='检查已导出的 scene.json；通过不等于游戏验证')
    validate.add_argument('scene')
    validate.set_defaults(handler=check)
    return cli


def main(argv=None):
    cli=parser()
    args=cli.parse_args(argv)
    try:
        return args.handler(args)
    except (ValueError, OSError, KeyError, TypeError) as error:
        cli.exit(2,f'错误：{error}\n')


if __name__=='__main__':
    sys.exit(main())
