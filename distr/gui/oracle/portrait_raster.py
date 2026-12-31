"""Depth-tested smooth shading for the native avatar portrait."""
import math

from numba import njit


@njit(cache=True)
def draw(canvas, depth, triangles, x, y, z, light, uv, texture, color, knit):
    """Interpolate light and material coordinates on the deformed surface."""
    size = len(canvas)
    th, tw = texture.shape[:2]
    for i, j, k in triangles:
        ax, ay = x[i], y[i]
        bx, by = x[j] - ax, y[j] - ay
        cx, cy = x[k] - ax, y[k] - ay
        det = bx * cy - by * cx
        if det >= -1e-6:
            continue
        left = max(0, math.ceil(min(ax, x[j], x[k])))
        right = min(size, math.floor(max(ax, x[j], x[k])) + 1)
        top = max(0, math.ceil(min(ay, y[j], y[k])))
        bottom = min(size, math.floor(max(ay, y[j], y[k])) + 1)
        for row in range(top, bottom):
            for col in range(left, right):
                b = ((col - ax) * cy - (row - ay) * cx) / det
                c = ((row - ay) * bx - (col - ax) * by) / det
                a = 1 - b - c
                if min(a, b, c) < -1e-6:
                    continue
                dist = a*z[i] + b*z[j] + c*z[k]
                if dist >= depth[row, col]:
                    continue
                u = a*uv[i, 0] + b*uv[j, 0] + c*uv[k, 0]
                v = a*uv[i, 1] + b*uv[j, 1] + c*uv[k, 1]
                tx, ty = int(u * tw) % tw, int(v * th) % th
                if texture[ty, tx, 3] < .15:
                    continue
                depth[row, col] = dist
                canvas[row, col, 3] = 255
                for channel in range(3):
                    value = texture[ty, tx, channel] * color[channel]
                    if knit:
                        # Follow the garment in rest space, including raised sleeves.
                        band = v + .027 * math.cos(14*u)
                        if band < 1.492 and (band * 29) % 1 < .42:
                            value = (.94, .84, .64)[channel]
                        value *= .94 + .06 * math.cos(1170*u + math.sin(920*v))
                    shading = a*light[i, channel] + b*light[j, channel] + c*light[k, channel]
                    canvas[row, col, channel] = min(255., 255.*value*shading)
