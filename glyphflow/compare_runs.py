"""Compare existing runs of the same normalized input, without refitting."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import numpy as np
from PIL import Image
from glyphflow import load_json, write_preview


def compare(directories, output, font):
    directories=[Path(directory).resolve() for directory in directories]
    output=Path(output).resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError('对照输出目录必须是新的或空的。')
    scenes=[load_json(directory/'scene.json') for directory in directories]
    font_bytes=Path(font).read_bytes()
    font_sha=hashlib.sha256(font_bytes).hexdigest()
    if any(scene.get('font',{}).get('sourceSha256')!=font_sha for scene in scenes):
        raise ValueError('切换对照要求各方案使用相同字体；自定义字体请用 --font 指定。')
    targets=[np.asarray(Image.open(directory/'target.png').convert('RGB')) for directory in directories]
    reference=targets[0]
    if any(target.shape!=reference.shape or not np.array_equal(target,reference) for target in targets[1:]):
        raise ValueError('比较对象必须使用相同的标准化 target.png。')
    entries=[]
    for directory,scene in zip(directories,scenes):
        rendered=np.asarray(Image.open(directory/'preview.png').convert('RGB'),dtype=np.float64)
        if rendered.shape!=reference.shape:
            raise ValueError('预览尺寸与标准化输入不同。')
        text=sum(layer.get('kind','text')=='text' for layer in scene['layers'])
        shape=len(scene['layers'])-text
        mse=float(np.square(rendered-reference.astype(np.float64)).mean())
        entry={'run':directory.name,'drawableLayers':len(scene['layers']),'shapeLayers':shape,'textFrames':text,'pixelMse':mse}
        entries.append(entry)
    baseline=entries[0]
    for scene,entry,directory in zip(scenes,entries,directories):
        entry['layersSavedPercent']=100*(1-entry['drawableLayers']/max(1,baseline['drawableLayers']))
        entry['pixelMseChangePercent']=100*(entry['pixelMse']/max(1e-9,baseline['pixelMse'])-1)
        scene['artifactBase']=os.path.relpath(directory,output)
        if scene.get('structuralAnalysis'):scene['analysisBase']=scene['artifactBase']
        scene['displayName']=f"{directory.name} · {entry['shapeLayers']}图形 + {entry['textFrames']}文本"
    output.mkdir(parents=True,exist_ok=True)
    write_preview(output,scenes,font_bytes)
    result={'description':'Same normalized input; full-resolution RGB pixel MSE, not a game or perceptual quality score.','runs':entries}
    (output/'comparison.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='比较同一输入的已有构图，生成可切换的离线对照。')
    parser.add_argument('runs',nargs='+')
    parser.add_argument('--output',required=True)
    parser.add_argument('--font',default=str(Path(__file__).resolve().parent/'assets/DejaVuSans.ttf'))
    args=parser.parse_args()
    compare(args.runs,args.output,args.font)
