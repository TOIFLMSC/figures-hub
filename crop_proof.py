"""Local pixel registration. A crop is supporting evidence, never a product ID."""
from functools import lru_cache
import json
from pathlib import Path

VERSION = 'gray-tiles-v1'


@lru_cache(maxsize=6)
def gray(path):
    from PIL import Image, ImageOps
    with Image.open(path) as src:
        if (min(src.size) < 120 or src.width * src.height > 50_000_000
                or max(src.size)>6*min(src.size)):
            return None
        return ImageOps.exif_transpose(src).convert('L')


def resized(image, width):
    import numpy as np
    return np.asarray(image.resize((width, round(image.height*width/image.width))), dtype=float)


def locate(frame, template):
    import numpy as np
    from scipy.signal import correlate
    h,w = template.shape
    def sums(x):
        t = np.pad(x.cumsum(0).cumsum(1), ((1,0),(1,0)))
        return t[h:,w:] - t[:-h,w:] - t[h:,:-w] + t[:-h,:-w]
    delta = template-template.mean()
    norm = np.sqrt(np.maximum(1, sums(frame*frame)-sums(frame)**2/template.size) * (delta*delta).sum())
    score = correlate(frame,delta,mode='valid',method='fft')/np.maximum(1,norm)
    y,x = np.unravel_index(score.argmax(),score.shape)
    return float(score[y,x]), int(y), int(x)


def register(small, full):
    """Search a scale pyramid, then require independent matching textured regions."""
    import numpy as np
    if small is None or full is None or not (.45 <= small.width/small.height <= 2.5):
        return None
    base = 48
    probe = resized(small,base)
    if probe.std()<12:return None
    best = (0,0,0,0)
    start = max(base,round(probe.shape[0]*full.width/full.height))
    for width in range(start,base*3+1,2):
        frame = resized(full,width)
        if frame.shape[0] < probe.shape[0] or frame.size > 7*probe.size:continue
        best = max(best,(*locate(frame,probe),width))
    confidence,top,left,width = best
    if confidence < .64:return None
    image = resized(full,width*4)
    query = resized(small,base*4)
    h,w = query.shape
    points = []
    for i in range(5):
        for j in range(7):
            y,x = h*i//5,w*j//7
            tile = query[y:h*(i+1)//5,x:w*(j+1)//7]
            if tile.std()<13:continue
            Y,X = top*4+y,left*4+x
            sy,sx = max(0,Y-7),max(0,X-7)
            patch = image[sy:Y+tile.shape[0]+7,sx:X+tile.shape[1]+7]
            if min(np.subtract(patch.shape,tile.shape))<0:continue
            score,dy,dx = locate(patch,tile)
            if score>=.92:
                points.append((i,j,sy+dy-Y,sx+dx-X))
    if not points:return None
    cy,cx = np.median(np.asarray(points)[:,2:],axis=0)
    cells = [(i,j) for i,j,y,x in points if abs(y-cy)<=3 and abs(x-cx)<=3]
    quadrants = {(2*i//5,2*j//7) for i,j in cells}
    if len(cells)<15 or len(quadrants)!=4 or len({j for i,j in cells})<5:return None
    return dict(score=round(confidence,4), tiles=len(cells), scale=round(width/base,3))


def run(media, jobs):
    result = {}
    for key, (small, large) in jobs.items():
        matches = []
        for name in large:
            evidence = register(gray(media/small), gray(media/name))
            if evidence:matches.append(dict(evidence,frame=name))
        result[key] = matches
    return result


if __name__ == '__main__':
    import sys
    params = json.loads(Path(sys.argv[1]).read_text('utf8'))
    Path(sys.argv[2]).write_text(json.dumps(run(Path(params['media']),params['jobs'])),'utf8')
