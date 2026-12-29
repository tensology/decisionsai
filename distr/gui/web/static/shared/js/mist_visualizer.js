(function () {
    'use strict';

    var FIELD_SIZE = 72;

    function hexToRgb(hex) {
        var raw = String(hex || '#94a3b8').trim().replace(/^#/, '');
        if (raw.length === 3) raw = raw[0] + raw[0] + raw[1] + raw[1] + raw[2] + raw[2];
        if (raw.length !== 6) return [148, 163, 184];
        var n = parseInt(raw, 16);
        if (isNaN(n)) return [148, 163, 184];
        return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
    }

    function samplePalette(pal, t) {
        var n = pal.length;
        if (!n) return [148, 163, 184];
        if (n === 1) return pal[0];
        var wrapped = ((t % 1) + 1) % 1 * n;
        var i0 = Math.floor(wrapped) % n;
        var i1 = (i0 + 1) % n;
        var f = wrapped - Math.floor(wrapped);
        var c0 = pal[i0];
        var c1 = pal[i1];
        return [
            c0[0] + (c1[0] - c0[0]) * f,
            c0[1] + (c1[1] - c0[1]) * f,
            c0[2] + (c1[2] - c0[2]) * f
        ];
    }

    function hueRotateAndSat(r, g, b, angle, sat) {
        var cosA = Math.cos(angle);
        var sinA = Math.sin(angle);
        var k = 1 / 3;
        var sk = Math.sqrt(k);
        var m00 = cosA + k * (1 - cosA);
        var m01 = k * (1 - cosA) - sk * sinA;
        var m02 = k * (1 - cosA) + sk * sinA;
        var m10 = k * (1 - cosA) + sk * sinA;
        var m11 = cosA + k * (1 - cosA);
        var m12 = k * (1 - cosA) - sk * sinA;
        var m20 = k * (1 - cosA) - sk * sinA;
        var m21 = k * (1 - cosA) + sk * sinA;
        var m22 = cosA + k * (1 - cosA);
        var nr = r * m00 + g * m01 + b * m02;
        var ng = r * m10 + g * m11 + b * m12;
        var nb = r * m20 + g * m21 + b * m22;
        if (Math.abs(sat - 1) > 0.001) {
            var lum = 0.299 * nr + 0.587 * ng + 0.114 * nb;
            nr = lum + (nr - lum) * sat;
            ng = lum + (ng - lum) * sat;
            nb = lum + (nb - lum) * sat;
        }
        return [
            Math.max(0, Math.min(255, nr)),
            Math.max(0, Math.min(255, ng)),
            Math.max(0, Math.min(255, nb))
        ];
    }

    function applyClipPath(ctx, shape, w, h, cornerRadius) {
        var kind = String(shape || 'freeform').toLowerCase();
        ctx.beginPath();
        if (kind === 'circle' || kind === 'round') {
            var r = Math.min(w, h) * 0.5;
            ctx.arc(w * 0.5, h * 0.5, r, 0, Math.PI * 2);
        } else if (kind === 'oval') {
            ctx.ellipse(w * 0.5, h * 0.5, w * 0.5, h * 0.42, 0, 0, Math.PI * 2);
        } else if (kind === 'rounded_square') {
            var rad = Math.max(0, Math.min(0.5, Number(cornerRadius) || 0.18)) * Math.min(w, h);
            ctx.moveTo(rad, 0);
            ctx.lineTo(w - rad, 0);
            ctx.quadraticCurveTo(w, 0, w, rad);
            ctx.lineTo(w, h - rad);
            ctx.quadraticCurveTo(w, h, w - rad, h);
            ctx.lineTo(rad, h);
            ctx.quadraticCurveTo(0, h, 0, h - rad);
            ctx.lineTo(0, rad);
            ctx.quadraticCurveTo(0, 0, rad, 0);
        } else if (kind === 'triangle') {
            ctx.moveTo(w * 0.5, 2);
            ctx.lineTo(w - 2, h - 2);
            ctx.lineTo(2, h - 2);
        } else if (kind === 'diamond') {
            ctx.moveTo(w * 0.5, 2);
            ctx.lineTo(w - 2, h * 0.5);
            ctx.lineTo(w * 0.5, h - 2);
            ctx.lineTo(2, h * 0.5);
        } else if (kind === 'hexagon') {
            var cx = w * 0.5;
            var cy = h * 0.5;
            var rx = w * 0.49;
            var ry = h * 0.49;
            for (var i = 0; i < 6; i++) {
                var a = (Math.PI / 3) * i - Math.PI * 0.5;
                var px = cx + rx * Math.cos(a);
                var py = cy + ry * Math.sin(a);
                if (i === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            }
        } else if (kind === 'cloud') {
            ctx.arc(w * 0.32, h * 0.55, w * 0.21, 0, Math.PI * 2);
            ctx.arc(w * 0.50, h * 0.40, w * 0.24, 0, Math.PI * 2);
            ctx.arc(w * 0.68, h * 0.54, w * 0.20, 0, Math.PI * 2);
            ctx.rect(w * 0.24, h * 0.52, w * 0.52, h * 0.24);
        } else if (kind === 'teardrop') {
            ctx.moveTo(w * 0.5, h * 0.04);
            ctx.bezierCurveTo(w * 0.96, h * 0.46, w * 0.94, h * 0.96, w * 0.5, h * 0.96);
            ctx.bezierCurveTo(w * 0.06, h * 0.96, w * 0.04, h * 0.46, w * 0.5, h * 0.04);
        } else {
            ctx.rect(0, 0, w, h);
        }
        ctx.closePath();
        ctx.clip();
    }

    function normalizeConfig(raw) {
        var c = raw && typeof raw === 'object' ? raw : {};
        return {
            mode: c.mode || 'mist',
            shape: c.shape || 'freeform',
            aspect_ratio: Number(c.aspect_ratio) || 1.0,
            corner_radius: c.corner_radius !== undefined ? Number(c.corner_radius) : 0.18,
            background_mode: c.background_mode || 'transparent',
            background_color: c.background_color || '#070913',
            background_opacity: c.background_opacity !== undefined ? Number(c.background_opacity) : 0.85,
            border_thickness: c.border_thickness !== undefined ? Number(c.border_thickness) : 0.0,
            edge_feather: c.edge_feather !== undefined ? Number(c.edge_feather) : 0.72,
            idle_palette: Array.isArray(c.idle_palette) && c.idle_palette.length ? c.idle_palette : ['#94a3b8', '#cbd5e1', '#64748b', '#e2e8f0'],
            tts_palette: Array.isArray(c.tts_palette) && c.tts_palette.length ? c.tts_palette : ['#ff00cc', '#00f5ff', '#a855f7', '#ffe600', '#00ff88'],
            color_theme: c.color_theme || 'mist',
            psychedelic_mode: c.psychedelic_mode !== undefined ? !!c.psychedelic_mode : true,
            hue_offset: c.hue_offset !== undefined ? Number(c.hue_offset) : 0.0,
            hue_shift_speed: c.hue_shift_speed !== undefined ? Number(c.hue_shift_speed) : 1.8,
            color_saturation: c.color_saturation !== undefined ? Number(c.color_saturation) : 1.35,
            tts_style: c.tts_style || 'bloom',
            tts_reactivity: c.tts_reactivity !== undefined ? Number(c.tts_reactivity) : 1.6,
            bass_weight: c.bass_weight !== undefined ? Number(c.bass_weight) : 1.3,
            mid_weight: c.mid_weight !== undefined ? Number(c.mid_weight) : 1.0,
            treble_weight: c.treble_weight !== undefined ? Number(c.treble_weight) : 1.1,
            smoke_density: c.smoke_density !== undefined ? Number(c.smoke_density) : 1.05,
            turbulence: c.turbulence !== undefined ? Number(c.turbulence) : 1.15,
            speed: c.speed !== undefined ? Number(c.speed) : 0.9,
            trail_decay: c.trail_decay !== undefined ? Number(c.trail_decay) : 0.88,
            glow_intensity: c.glow_intensity !== undefined ? Number(c.glow_intensity) : 1.15,
            rotation_speed: c.rotation_speed !== undefined ? Number(c.rotation_speed) : 0.25,
            scale: c.scale !== undefined ? Number(c.scale) : 1.0
        };
    }

    function create(initialConfig, options) {
        var opts = options || {};
        var size = opts.size || 192;
        var fieldN = opts.compact ? 48 : FIELD_SIZE;
        var canvas = document.createElement('canvas');
        canvas.width = size;
        canvas.height = size;
        canvas.dataset.mistVisualizer = 'true';
        if (opts.className) canvas.className = opts.className;
        if (opts.style) canvas.style.cssText = opts.style;

        var ctx = canvas.getContext('2d');
        var off = document.createElement('canvas');
        off.width = fieldN;
        off.height = fieldN;
        var offCtx = off.getContext('2d');
        var imgData = offCtx.createImageData(fieldN, fieldN);
        var trail = new Float32Array(fieldN * fieldN * 4);

        var cfg = normalizeConfig(initialConfig);
        var idlePal = cfg.idle_palette.map(hexToRgb);
        var ttsPal = cfg.tts_palette.map(hexToRgb);

        var speaking = !!opts.speaking;
        var demoPulse = !!opts.demoPulse;
        var disposed = false;
        var rafId = null;
        var phase = Math.random() * 6.0;
        var ttsBlend = speaking ? 0.8 : 0.0;
        var lastTs = performance.now();
        var firstFrame = true;
        var pointerX = 0;
        var pointerY = 0;
        var pointerBoost = 0;

        if (opts.interactive) {
            canvas.addEventListener('pointermove', function (e) {
                var rect = canvas.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                pointerX = ((e.clientX - rect.left) / rect.width) * 2 - 1;
                pointerY = ((e.clientY - rect.top) / rect.height) * 2 - 1;
                pointerBoost = Math.min(1.0, pointerBoost + 0.18);
            });
        }

        function renderFrame(dt) {
            var targetSpeak = speaking;
            var rms = 0;
            var bass = 0;
            var mid = 0;
            var treble = 0;
            if (targetSpeak) {
                rms = 0.48 + 0.32 * Math.abs(Math.sin(phase * 3.8)) + 0.18 * Math.abs(Math.sin(phase * 7.1));
                bass = 0.42 + 0.4 * Math.abs(Math.sin(phase * 2.6));
                mid = 0.45 + 0.35 * Math.abs(Math.cos(phase * 5.2));
                treble = 0.35 + 0.45 * Math.abs(Math.sin(phase * 8.4));
            } else if (demoPulse) {
                // Keep a visible billowing mist + subtle psychedelic shimmer on the grid card
                var wave = 0.28 + 0.34 * (0.5 + 0.5 * Math.sin(phase * 0.85));
                rms = wave;
                bass = wave * 0.85;
                mid = wave * 0.95;
                treble = wave * 0.8;
            }

            var targetBlend = Math.min(1, rms * cfg.tts_reactivity * 1.4 + (targetSpeak ? 0.35 : 0));
            ttsBlend = firstFrame
                ? targetBlend
                : ttsBlend + (targetBlend - ttsBlend) * Math.min(1, dt * (targetBlend > ttsBlend ? 6.5 : 2.5));
            pointerBoost = Math.max(0, pointerBoost - dt * 1.8);

            var bassE = bass * cfg.bass_weight * cfg.tts_reactivity;
            var midE = mid * cfg.mid_weight * cfg.tts_reactivity;
            var trebleE = treble * cfg.treble_weight * cfg.tts_reactivity;
            var energy = Math.min(2.4, bassE * 0.45 + midE * 0.35 + trebleE * 0.25 + pointerBoost * 0.35);

            var invScale = 1 / Math.max(0.3, cfg.scale);
            var rot = phase * cfg.rotation_speed + bassE * 0.2;
            var cosR = Math.cos(rot);
            var sinR = Math.sin(rot);
            var turb = cfg.turbulence * (1 + energy * 0.6);
            var decay = firstFrame
                ? 0
                : Math.min(0.92, Math.max(0.35, cfg.trail_decay * (cfg.background_mode === 'transparent' ? 0.84 : 0.92)));
            var invDecay = 1 - decay;
            var bgRgb = hexToRgb(cfg.background_color);
            var bgOp = Math.max(0, Math.min(1, cfg.background_opacity));
            var baseHueRad = ((Number(cfg.hue_offset) || 0) * Math.PI) / 180;
            var dynHueRad = (cfg.psychedelic_mode && ttsBlend > 0.02)
                ? (phase * cfg.hue_shift_speed * 1.4 + midE * 1.1) * ttsBlend
                : 0;
            var hueAngle = baseHueRad + dynHueRad;
            var sat = cfg.color_saturation;
            var density = cfg.smoke_density * (0.74 + 0.45 * ttsBlend + bassE * 0.2);

            var data = imgData.data;
            var mode = cfg.mode;
            var ts = cfg.tts_style;
            var feather = cfg.edge_feather;
            var edgeStart = Math.max(0.05, 1 - feather);

            for (var py = 0; py < fieldN; py++) {
                var ny = (py / (fieldN - 1)) * 2 - 1;
                for (var px = 0; px < fieldN; px++) {
                    var nx = (px / (fieldN - 1)) * 2 - 1;
                    var gr = Math.sqrt(nx * nx + ny * ny);
                    var x = (nx * cosR - ny * sinR) * invScale;
                    var y = (nx * sinR + ny * cosR) * invScale;
                    if (pointerBoost > 0.01) {
                        var dxp = nx - pointerX;
                        var dyp = ny - pointerY;
                        var dp = Math.exp(-(dxp * dxp + dyp * dyp) * 3.5) * pointerBoost * 0.35;
                        x += -dyp * dp;
                        y += dxp * dp;
                    }
                    var r = gr * invScale;
                    var ang = Math.atan2(ny, nx) + rot;
                    var field = 0;
                    var colorIdx = 0;

                    if (mode === 'plasma') {
                        field = (
                            Math.sin(x * 3.4 * turb + phase * 1.3) +
                            Math.sin(y * 3.1 * turb - phase * 1.1) +
                            Math.sin((x + y) * 2.5 * turb + phase * 0.9) +
                            Math.sin(r * (5.2 + bassE * 2.5) - phase * 2.0)
                        ) * 0.25 + 0.5;
                        colorIdx = field + phase * 0.18;
                    } else if (mode === 'milkdrop') {
                        var warpR = r + 0.14 * Math.sin(ang * 4 + phase * 1.8) * (0.4 + midE);
                        var swirl = ang + warpR * (2.2 + bassE * 1.8) - phase * 1.4;
                        field = (0.5 + 0.5 * Math.sin(warpR * (7 + trebleE * 3) - phase * 2.6 + Math.cos(swirl * 3))) * Math.max(0, Math.min(1, 1.15 - r * 0.65));
                        colorIdx = (swirl / (Math.PI * 2)) + warpR * 0.7 + phase * 0.22;
                    } else if (mode === 'aurora') {
                        var curtain = Math.sin(x * (3 * turb) + Math.sin(y * 2.4 - phase * 1.2) * (1.2 + midE));
                        var wave = Math.cos(y * 2.2 - phase * 1.5 + curtain * 1.4);
                        field = Math.max(0, Math.min(1, 0.55 + 0.45 * (curtain * 0.6 + wave * 0.4)));
                        colorIdx = x * 0.4 + field * 0.7 + phase * 0.15;
                    } else if (mode === 'vortex') {
                        var twist = ang * 3 + r * (5 * turb + bassE * 2.5) - phase * 2.4;
                        field = 0.5 + 0.5 * Math.sin(twist) * Math.exp(-r * 0.75);
                        colorIdx = (twist / (Math.PI * 2)) + phase * 0.2;
                    } else if (mode === 'rain') {
                        var streak = Math.sin((x * 16 + y * 3.5) * turb) * Math.sin(y * 7.5 - phase * 6.5 - Math.sin(x * 11) * 2.5);
                        var drops = Math.pow(Math.max(0, streak), 1.6);
                        var haze = 0.25 + 0.25 * Math.sin(x * 2.5 + phase * 0.6) * Math.cos(y * 2 - phase * 0.5);
                        field = Math.max(0, Math.min(1, drops * (0.85 + trebleE * 0.4) + haze));
                        colorIdx = y * 0.35 + drops * 0.6 + phase * 0.14;
                    } else if (mode === 'storm') {
                        var swx = x + 0.38 * turb * Math.sin(y * 2.6 + phase * 1.1);
                        var swy = y + 0.35 * turb * Math.cos(x * 2.4 - phase * 0.9);
                        var cloud = Math.max(0, Math.min(1, (Math.sin(swx * 3.2 + phase) * Math.cos(swy * 2.9 - phase * 0.8)) * 0.45 + 0.48));
                        var bolt = Math.exp(-Math.abs(x + 0.28 * Math.sin(y * 6 + phase * 3.5)) * 11) * (0.35 + bassE * 0.85);
                        field = Math.max(0, Math.min(1, cloud * 0.75 + bolt));
                        colorIdx = cloud * 0.6 + bolt * 0.9 + phase * 0.2;
                    } else if (mode === 'snow') {
                        var s1 = Math.pow(Math.max(0, Math.sin(x * 10.5 + Math.sin(y * 3 + phase * 0.7)) * Math.sin(y * 10.5 - phase * 1.8)), 2.4);
                        var s2 = Math.pow(Math.max(0, Math.cos(x * 15 - phase * 0.6) * Math.cos(y * 14 - phase * 2.3)), 2.8);
                        var drift = 0.22 + 0.2 * Math.sin(x * 2.2 + phase * 0.4) * Math.cos(y * 2 - phase * 0.3);
                        field = Math.max(0, Math.min(1, (s1 + s2 * 0.8) * (1.2 + trebleE * 0.4) + drift));
                        colorIdx = (s1 + s2) * 0.5 + y * 0.25 + phase * 0.08;
                    } else if (mode === 'fire') {
                        var rise = y + phase * (1.5 + bassE * 0.8);
                        var flicker = Math.sin(x * 4.5 * turb + Math.sin(rise * 3.2) * 1.3) * Math.cos(rise * 3.8 + x * 2);
                        var plume = Math.max(0, Math.min(1, 0.65 - y * 0.45 - Math.abs(x) * 0.55 + flicker * 0.35));
                        field = Math.max(0, Math.min(1, plume * (1 + energy * 0.35)));
                        colorIdx = field * 0.85 - y * 0.25 + phase * 0.16;
                    } else if (mode === 'ocean') {
                        var ow1 = Math.sin(x * 3.8 * turb + phase * 1.4 + Math.cos(y * 2.2 - phase * 0.8));
                        var ow2 = Math.cos(y * 4.6 - phase * 1.9 + Math.sin(x * 3 + phase) * (1 + bassE * 0.6));
                        field = Math.max(0, Math.min(1, 0.5 + 0.35 * ow1 + 0.28 * ow2));
                        colorIdx = y * 0.45 + field * 0.55 + phase * 0.12;
                    } else if (mode === 'nebula') {
                        var nwx = x + 0.42 * turb * Math.sin(y * 2.1 + phase * 0.55);
                        var nwy = y + 0.42 * turb * Math.cos(x * 2.3 - phase * 0.48);
                        var gas = 0.5 + 0.5 * Math.sin(nwx * 3.1 + nwy * 2.7 + phase * 0.6) * Math.cos(nwx * 2.4 - nwy * 3.3 - phase * 0.5);
                        var stars = Math.pow(Math.max(0, Math.sin(x * 17 + y * 13) * Math.cos(x * 11 - y * 19)), 4);
                        field = Math.max(0, Math.min(1, gas * 0.82 + stars * (0.65 + trebleE * 0.5)));
                        colorIdx = gas * 1.1 + r * 0.4 + phase * 0.14;
                    } else if (mode === 'spectrum_ring') {
                        var ringR = 0.48 + 0.16 * Math.sin(ang * 6 + phase * 2) * (0.25 + trebleE) + bassE * 0.12;
                        var ring = Math.exp(-((r - ringR) * (r - ringR)) / (0.025 + 0.03 * cfg.smoke_density));
                        var smoke = 0.5 + 0.5 * Math.sin(x * 3 + phase) * Math.cos(y * 3 - phase * 0.8);
                        field = Math.max(0, Math.min(1, ring * 1.15 + smoke * 0.35 * (1 - r * 0.7)));
                        colorIdx = (ang / (Math.PI * 2)) + r * 0.5 + phase * 0.25;
                    } else {
                        var wx = x + 0.32 * turb * Math.sin(y * 2.4 + phase * 0.85) + 0.18 * Math.cos(x * 3.6 - phase * 0.65);
                        var wy = y + 0.32 * turb * Math.cos(x * 2.2 - phase * 0.75) + 0.18 * Math.sin(y * 3.4 + phase * 0.95);
                        var n1 = Math.sin(wx * 2.8 + phase * 0.7) * Math.cos(wy * 2.6 - phase * 0.6);
                        var n2 = Math.sin((wx * 4.7 - wy * 3.9) + phase * 1.35) * 0.5;
                        var n3 = Math.cos((wx * 7.2 + wy * 6.4) - phase * 1.9) * (0.28 + trebleE * 0.2);
                        field = Math.max(0, Math.min(1, (n1 + n2 + n3) * 0.36 + 0.52));
                        colorIdx = field * 0.9 + (wx - wy) * 0.22 + phase * 0.16;
                    }

                    if (ttsBlend > 0.02) {
                        if (ts === 'ripple') {
                            field = Math.max(0, Math.min(1, field + Math.sin(r * (11 + bassE * 4) - phase * 6.5) * 0.25 * ttsBlend));
                        } else if (ts === 'tendrils') {
                            field = Math.max(0, Math.min(1, field * 0.82 + Math.abs(Math.sin(ang * 5 + r * 4 - phase * 3.2)) * 0.35 * ttsBlend));
                        } else if (ts === 'warp') {
                            field = Math.max(0, Math.min(1, field + Math.sin(x * y * 6 + phase * 4) * 0.32 * ttsBlend));
                        } else if (ts === 'spectrum_ring') {
                            var pr = 0.42 + bassE * 0.18;
                            field = Math.max(0, Math.min(1, field + Math.exp(-((r - pr) * (r - pr)) / 0.03) * 0.55 * ttsBlend));
                        } else {
                            var bloom = Math.exp(-(r * r) / (0.35 + bassE * 0.35)) * 0.45 * ttsBlend;
                            field = Math.max(0, Math.min(1, field * (1 + 0.35 * ttsBlend) + bloom));
                        }
                    }

                    var cIdle = samplePalette(idlePal, colorIdx);
                    var cTts = samplePalette(ttsPal, colorIdx + phase * 0.15 * cfg.hue_shift_speed);
                    var cr = cIdle[0] * (1 - ttsBlend) + cTts[0] * ttsBlend;
                    var cg = cIdle[1] * (1 - ttsBlend) + cTts[1] * ttsBlend;
                    var cb = cIdle[2] * (1 - ttsBlend) + cTts[2] * ttsBlend;

                    if (Math.abs(hueAngle) > 0.001 || Math.abs(sat - 1) > 0.001) {
                        var rotRgb = hueRotateAndSat(cr, cg, cb, hueAngle, sat);
                        cr = rotRgb[0]; cg = rotRgb[1]; cb = rotRgb[2];
                    }

                    var radialMask = 1;
                    if (feather > 0.01) {
                        var wisp = cfg.shape === 'freeform'
                            ? (0.14 * Math.sin(ang * 3 + phase * 0.7) + 0.09 * Math.cos(ang * 5 - phase * 0.5)) * feather
                            : 0;
                        var effR = Math.max(0, Math.min(1.4, gr + wisp));
                        var gauss = Math.exp(-(effR * effR) * (1.4 + feather * 2.8));
                        var outer = Math.max(0, Math.min(1, (1 - gr) / Math.max(0.18, feather * 0.75)));
                        outer = outer * outer * (3 - 2 * outer);
                        radialMask = gauss * outer;
                    }
                    var alpha = Math.max(0, Math.min(1, field * density * radialMask));

                    if (cfg.glow_intensity > 0.01) {
                        var gBoost = 0.85 + Math.pow(field, 2.2) * cfg.glow_intensity * (0.35 + 0.75 * ttsBlend);
                        cr = Math.min(255, cr * gBoost);
                        cg = Math.min(255, cg * gBoost);
                        cb = Math.min(255, cb * gBoost);
                    }

                    var idx = (py * fieldN + px) * 4;
                    trail[idx] = trail[idx] * decay + cr * invDecay;
                    trail[idx + 1] = trail[idx + 1] * decay + cg * invDecay;
                    trail[idx + 2] = trail[idx + 2] * decay + cb * invDecay;
                    trail[idx + 3] = trail[idx + 3] * decay + (alpha * 255) * invDecay;

                    if (cfg.background_mode === 'fixed') {
                        var fgA = trail[idx + 3] / 255;
                        data[idx] = Math.min(255, trail[idx] * fgA + bgRgb[0] * (1 - fgA));
                        data[idx + 1] = Math.min(255, trail[idx + 1] * fgA + bgRgb[1] * (1 - fgA));
                        data[idx + 2] = Math.min(255, trail[idx + 2] * fgA + bgRgb[2] * (1 - fgA));
                        data[idx + 3] = Math.min(255, (fgA + bgOp * (1 - fgA)) * 255);
                    } else {
                        data[idx] = Math.min(255, trail[idx]);
                        data[idx + 1] = Math.min(255, trail[idx + 1]);
                        data[idx + 2] = Math.min(255, trail[idx + 2]);
                        data[idx + 3] = Math.min(255, trail[idx + 3]);
                    }
                }
            }

            offCtx.putImageData(imgData, 0, 0);
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            ctx.save();
            applyClipPath(ctx, cfg.shape, canvas.width, canvas.height, cfg.corner_radius);
            ctx.imageSmoothingEnabled = true;
            ctx.drawImage(off, 0, 0, canvas.width, canvas.height);
            ctx.restore();

            var borderW = Math.max(0, Number(cfg.border_thickness) || 0);
            if (borderW > 0.01) {
                ctx.save();
                applyClipPath(ctx, cfg.shape, canvas.width, canvas.height, cfg.corner_radius);
                ctx.strokeStyle = 'rgba(255, 255, 255, 0.78)';
                ctx.lineWidth = borderW * 2;
                ctx.stroke();
                ctx.restore();
            }
            firstFrame = false;
        }

        function loop(ts) {
            if (disposed) return;
            if (!canvas.isConnected) {
                lastTs = ts;
                rafId = requestAnimationFrame(loop);
                return;
            }
            var elapsed = (ts - lastTs) / 1000;
            // Throttle compact grid cards to ~30 FPS without starving 60/120 Hz displays
            if (opts.compact === true && elapsed < 0.032) {
                rafId = requestAnimationFrame(loop);
                return;
            }
            lastTs = ts;
            var dt = Math.max(0.008, Math.min(0.08, elapsed));
            phase += dt * Math.max(0.25, cfg.speed) * (1 + ttsBlend * 0.9);
            renderFrame(dt);
            rafId = requestAnimationFrame(loop);
        }

        // Draw one immediate frame so screenshots and initial paint are never blank
        renderFrame(0.033);
        rafId = requestAnimationFrame(loop);

        canvas._mistController = {
            setConfig: function (next) {
                cfg = normalizeConfig(next);
                idlePal = cfg.idle_palette.map(hexToRgb);
                ttsPal = cfg.tts_palette.map(hexToRgb);
                renderFrame(0.016);
            },
            setSpeaking: function (isSpeaking) {
                speaking = !!isSpeaking;
            },
            isSpeaking: function () {
                return speaking;
            },
            dispose: function () {
                disposed = true;
                if (rafId !== null) cancelAnimationFrame(rafId);
                rafId = null;
            }
        };

        return canvas;
    }

    function dispose(el) {
        if (el && el._mistController) {
            el._mistController.dispose();
        }
    }

    window.DecisionsMistVisualizer = {
        create: create,
        dispose: dispose,
        normalizeConfig: normalizeConfig
    };
})();
