"""PJSK border-flood background removal and aligned foreground preparation.

The upstream profile replaces border-connected, seed-similar colours. This
adapter preserves that four-connected algorithm but clears their alpha for
editable foreground fitting. It is colour-based background simplification;
the returned mask guides fitting and is never applied to exported layers.
"""
from pathlib import Path
import hashlib
import math
import numpy as np
from PIL import Image, ImageOps
import glyphflow_core as core

UPSTREAM_URL='https://github.com/trista144/pjsk-roller/blob/8386d74c0aeca16d4b8e2ccc94f64e317545489c/profile.html#L2618'
UPSTREAM_COMMIT='8386d74c0aeca16d4b8e2ccc94f64e317545489c'


def remove_edge_background(image, tolerance=26, seed_mode='edge', seed_color=None):
    """Return a new RGBA and measured metadata, preserving enclosed same-colour ink.

    ``edge`` samples the same eight corner/mid-edge locations as pjsk-roller.
    ``color`` uses one explicitly selected colour instead, useful when the
    subject touches the image border. Only border-connected matches are removed.
    """
    tolerance=core._integer(tolerance,'tolerance',0,255)
    if seed_mode not in ('edge','color'):
        raise ValueError('seed_mode must be edge or color.')
    rgba=np.array(image.convert('RGBA'),dtype=np.uint8,copy=True)
    height,width=rgba.shape[:2]
    if width*height>40_000_000:
        raise ValueError('Background removal input exceeds 40 million pixels.')
    if seed_mode=='color':
        if seed_color is None:
            raise ValueError('Explicit background colour is required for seed_mode=color.')
        seeds=[core._rgb(seed_color)]
    else:
        left,right=min(2,width-1),max(0,width-3)
        top,bottom=min(2,height-1),max(0,height-3)
        positions=[(left,top),(right,top),(left,bottom),(right,bottom),
                   (width//2,top),(width//2,bottom),(left,height//2),(right,height//2)]
        seeds=list(dict.fromkeys(tuple(int(v) for v in rgba[y,x,:3]) for x,y in positions if rgba[y,x,3]>0))
    eligible=rgba[:,:,3]==0
    rgb=rgba[:,:,:3].astype(np.int16)
    for seed in seeds:
        eligible |= np.max(np.abs(rgb-np.asarray(seed,dtype=np.int16)),axis=2)<=tolerance
    eligible=eligible.ravel()
    seen=np.zeros(width*height,dtype=np.bool_)
    queue=np.empty(width*height,dtype=np.int32)
    head=tail=0
    def push(index):
        nonlocal tail
        if not seen[index] and eligible[index]:
            seen[index]=True;queue[tail]=index;tail+=1
    for x in range(width):
        push(x);push((height-1)*width+x)
    for y in range(height):
        push(y*width);push(y*width+width-1)
    while head<tail:
        index=int(queue[head]);head+=1
        x=index%width
        if x:push(index-1)
        if x+1<width:push(index+1)
        if index>=width:push(index-width)
        if index+width<width*height:push(index+width)
    removed=seen.reshape(height,width)
    removed_visible=int(np.count_nonzero(removed & (rgba[:,:,3]>0)))
    rgba[removed]=0
    rgba[rgba[:,:,3]==0,:3]=0
    if not np.any(rgba[:,:,3]):
        raise ValueError('去背后前景为空，请降低容差或改为指定背景色。')
    metadata={'mode':'edge','provider':'pjsk-roller-border-flood','upstreamUrl':UPSTREAM_URL,
              'upstreamCommit':UPSTREAM_COMMIT,'tolerance':tolerance,'seedMode':seed_mode,
              'seedColors':['#'+''.join(f'{channel:02x}' for channel in seed) for seed in seeds],
              'removedPixels':removed_visible,'foregroundFraction':float(np.mean(rgba[:,:,3]/255.0)),
              'modelInference':False,'method':'four-connected border flood; alpha clearing adapter'}
    return Image.fromarray(rgba),metadata


def _source_and_mask(path,mask_path):
    with Image.open(path) as opened:
        original=opened.size;orientation=int(opened.getexif().get(274,1));source_format=opened.format
        if opened.width*opened.height>40_000_000:
            raise ValueError('Input raster exceeds 40 million pixels.')
        image=ImageOps.exif_transpose(opened).convert('RGBA')
    if mask_path:
        with Image.open(mask_path) as opened_mask:
            has_orientation=int(opened_mask.getexif().get(274,1))!=1
            if has_orientation:
                mask=ImageOps.exif_transpose(opened_mask).convert('L')
            elif opened_mask.size==original:
                copied=opened_mask.copy()
                copied.getexif()[274]=orientation
                mask=ImageOps.exif_transpose(copied).convert('L')
            else:
                mask=opened_mask.convert('L')
        if mask.size!=image.size:
            raise ValueError('用户遮罩尺寸必须与原图一致（包含EXIF方向）。')
        array=np.array(image,copy=True)
        alpha=array[:,:,3].astype(np.uint16)*np.asarray(mask,dtype=np.uint16)
        array[:,:,3]=np.uint8(np.rint(alpha/255.0))
        image=Image.fromarray(array)
    array=np.array(image,copy=True)
    array[array[:,:,3]==0,:3]=0
    return Image.fromarray(array),original,source_format


def prepare_foreground(path,canvas_width,canvas_height,background,mode='none',tolerance=26,
                       seed_mode='edge',seed_color=None,crop_foreground=False,working_width=360,
                       transform=None,mask_path=None):
    """Return RGB canvas, working RGB, metadata, RGBA canvas, working alpha.

    None mode delegates to the existing RGB workflow exactly. Foreground modes
    retain alpha, remove background before image placement, and apply the same
    EXIF, crop and uniform transform to colour and alpha. x/y pan units refer
    to the output canvas, matching the upstream browser's drawImageCover.
    """
    if mode not in ('none','alpha','edge'):
        raise ValueError('background mode must be none, alpha or edge.')
    if mask_path and mode=='none':
        mode='alpha'
    transformed_none=mode=='none' and bool(transform) and any(transform.get(key,default)!=default for key,default in [('zoom',1),('panX',0),('panY',0),('rotate',0),('flip',False)])
    if mode=='none' and not transformed_none:
        canvas,target,metadata=core.load_target(path,canvas_width,canvas_height,background,
            fit=(transform or {}).get('fit','contain'),working_width=working_width)
        metadata['preprocessing']={'mode':'none','provider':'none','removedPixels':0,'modelInference':False}
        return canvas,target,metadata,canvas.convert('RGBA'),None
    canvas_width,canvas_height=core._dimensions(canvas_width,canvas_height)
    working_width=core._integer(working_width,'working_width',32,768)
    working_height=max(1,round(canvas_height*working_width/canvas_width))
    if working_height<8 or working_height>1024 or working_width*working_height>600_000:
        raise ValueError('Working image dimensions exceed the fitting limits.')
    path=Path(path).expanduser().resolve(strict=True)
    image,original,source_format=_source_and_mask(path,mask_path)
    oriented=image.size
    if not image.getchannel('A').getbbox():
        raise ValueError('输入图片或遮罩没有可见前景。')
    if mode=='edge':
        image,preprocessing=remove_edge_background(image,tolerance,seed_mode,seed_color)
    elif mode=='alpha':
        preprocessing={'mode':'alpha','provider':'input-alpha-or-mask','removedPixels':0,'modelInference':False}
    else:
        preprocessing={'mode':'none','provider':'none','removedPixels':0,'modelInference':False}
    preprocessing['usedUserMask']=bool(mask_path)
    preprocessing['cropForeground']=bool(crop_foreground)
    bbox=image.getchannel('A').getbbox()
    preprocessing['foregroundBounds']=list(bbox)
    if crop_foreground:
        image=image.crop(bbox)
    settings={'fit':'contain','zoom':1.0,'panX':0.0,'panY':0.0,'rotate':0.0,'flip':False}
    if transform:
        unknown=set(transform)-set(settings)
        if unknown:
            raise ValueError('Unknown image transform: '+', '.join(sorted(unknown)))
        settings.update(transform)
    if settings['fit'] not in ('contain','cover'):
        raise ValueError('fit must be contain or cover.')
    if not isinstance(settings['flip'],bool):
        raise ValueError('flip must be a boolean.')
    zoom=core._number(settings['zoom'],'zoom',0.1,8)
    pan_x=core._number(settings['panX'],'panX',-16384,16384)
    pan_y=core._number(settings['panY'],'panY',-16384,16384)
    angle=math.radians(core._number(settings['rotate'],'rotate',-36000,36000))
    ratio=(min if settings['fit']=='contain' else max)(canvas_width/image.width,canvas_height/image.height)*zoom
    flip=-1 if settings['flip'] else 1
    cosine,sine=math.cos(angle),math.sin(angle)
    a,b=flip*cosine/ratio,flip*sine/ratio
    d,e=-sine/ratio,cosine/ratio
    cx,cy=canvas_width/2+pan_x,canvas_height/2+pan_y
    affine=(a,b,image.width/2-a*cx-b*cy,d,e,image.height/2-d*cx-e*cy)
    if image.size==(canvas_width,canvas_height) and ratio==1 and not settings['flip'] and settings['rotate']%360==0 and pan_x==0 and pan_y==0:
        # A baked browser snapshot already has its final canvas geometry.
        # Even an identity bicubic RGBA transform changes unpremultiplied RGB
        # at partial alpha, so preserve these exact source pixels.
        rgba=image.copy()
    else:
        rgba=image.transform((canvas_width,canvas_height),Image.Transform.AFFINE,affine,
                             resample=Image.Resampling.BICUBIC,fillcolor=(0,0,0,0))
    rgba_array=np.array(rgba,copy=True)
    rgba_array[rgba_array[:,:,3]==0,:3]=0
    rgba=Image.fromarray(rgba_array)
    if not rgba.getchannel('A').getbbox():
        raise ValueError('变换后前景完全位于画布之外，请重新居中。')
    bg=core._rgb(background)
    composite=Image.new('RGBA',rgba.size,bg+(255,));composite.alpha_composite(rgba)
    canvas=composite.convert('RGB')
    target=np.asarray(canvas.resize((working_width,working_height),Image.Resampling.LANCZOS),dtype=np.float32)
    mask=np.asarray(rgba.getchannel('A').resize((working_width,working_height),Image.Resampling.LANCZOS),dtype=np.float32)/255
    metadata={'sourcePath':str(path),'sourceSha256':hashlib.sha256(path.read_bytes()).hexdigest(),
              'sourceFormat':source_format,'sourceOriginalSize':list(original),'sourceOrientedSize':list(oriented),
              'sourceKind':'raster-file','sourceProvenance':'caller supplied local raster',
              'fit':settings['fit'],'transform':settings,'sourceToCanvasScale':ratio,
              'canvas':{'width':canvas_width,'height':canvas_height},
              'working':{'width':working_width,'height':working_height,'canvasUnitsPerPixel':canvas_width/working_width},
              'preprocessing':preprocessing}
    return canvas,target,metadata,rgba,None if mode=='none' else mask


__all__=['remove_edge_background','prepare_foreground','UPSTREAM_URL','UPSTREAM_COMMIT']
