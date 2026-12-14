"""Conservative wire-only simplification inside already validated chunks."""
import math

def xyz(p):return [float(p[k]) for k in ('x','y','z')]

def simplify_chunk(points,origin,epsilon=1e-6):
    """Remove only between-points within1e-6yd of a3D straight segment.

    Original endpoints are retained. Unknown/nonfinite geometry is rejected;
    no new surface points or cross-block connections are constructed.
    """
    if not points:return []
    if not all(math.isfinite(x) for p in [origin]+[xyz(p) for p in points] for x in p):
        raise ValueError('nonfinite chunk geometry')
    result=[]
    for p in points:
        result.append(dict(p))
        while len(result)>=2:
            a=xyz(result[-3]) if len(result)>=3 else list(origin)
            b=xyz(result[-2]);c=xyz(result[-1]);v=[c[i]-a[i] for i in range(3)]
            den=sum(x*x for x in v)
            if den==0:break
            t=sum((b[i]-a[i])*v[i] for i in range(3))/den
            if not 0<=t<=1:break
            error=math.dist(b,[a[i]+t*v[i] for i in range(3)])
            if error>epsilon or math.dist(a[:2],c[:2])>7 or abs(c[2]-a[2])>3:break
            result.pop(-2)
    return result
