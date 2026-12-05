/**
 * Minimal, zero-dependency Adobe Photoshop (.psd) binary encoder.
 * Writes PSD v1 RGB 8-bit with both per-layer RGBA records and flattened composite image data,
 * opening cleanly in Adobe Photoshop, Photopea, GIMP, Affinity Photo, and macOS Preview.
 */

class ByteWriter {
    constructor(initialCapacity = 65536) {
        this.buf = new Uint8Array(initialCapacity);
        this.view = new DataView(this.buf.buffer);
        this.pos = 0;
    }

    ensure(extra) {
        if (this.pos + extra <= this.buf.length) return;
        let next = this.buf.length * 2;
        while (next < this.pos + extra) next *= 2;
        const grown = new Uint8Array(next);
        grown.set(this.buf.subarray(0, this.pos));
        this.buf = grown;
        this.view = new DataView(this.buf.buffer);
    }

    u8(v) {
        this.ensure(1);
        this.buf[this.pos++] = v & 0xff;
    }

    i16(v) {
        this.ensure(2);
        this.view.setInt16(this.pos, v, false);
        this.pos += 2;
    }

    u16(v) {
        this.ensure(2);
        this.view.setUint16(this.pos, v, false);
        this.pos += 2;
    }

    i32(v) {
        this.ensure(4);
        this.view.setInt32(this.pos, v, false);
        this.pos += 4;
    }

    u32(v) {
        this.ensure(4);
        this.view.setUint32(this.pos, v, false);
        this.pos += 4;
    }

    ascii(str) {
        this.ensure(str.length);
        for (let i = 0; i < str.length; i++) {
            this.buf[this.pos++] = str.charCodeAt(i) & 0x7f;
        }
    }

    bytes(arr) {
        this.ensure(arr.length);
        this.buf.set(arr, this.pos);
        this.pos += arr.length;
    }

    zeros(count) {
        this.ensure(count);
        this.buf.fill(0, this.pos, this.pos + count);
        this.pos += count;
    }

    pascalName(name) {
        const clean = String(name || 'Layer').replace(/[^\x20-\x7e]/g, '').slice(0, 250) || 'Layer';
        const len = clean.length;
        const padded = Math.ceil((len + 1) / 4) * 4;
        this.u8(len);
        this.ascii(clean);
        this.zeros(padded - (len + 1));
    }

    toUint8Array() {
        return this.buf.subarray(0, this.pos);
    }
}

function splitChannels(rgba, width, height) {
    const pxCount = width * height;
    const r = new Uint8Array(pxCount);
    const g = new Uint8Array(pxCount);
    const b = new Uint8Array(pxCount);
    const a = new Uint8Array(pxCount);
    for (let i = 0, p = 0; i < pxCount; i++, p += 4) {
        r[i] = rgba[p];
        g[i] = rgba[p + 1];
        b[i] = rgba[p + 2];
        a[i] = rgba[p + 3];
    }
    return { r, g, b, a };
}

/**
 * Encode a multi-layer PSD Blob.
 * @param {number} width
 * @param {number} height
 * @param {Array<{name: string, visible: boolean, opacity: number, rgba: Uint8ClampedArray}>} layers Bottom-to-top
 * @param {Uint8ClampedArray} compositeRgba Flattened canvas RGBA data
 * @returns {Blob}
 */
export function encodePsdBlob(width, height, layers, compositeRgba) {
    const w = Math.max(1, Math.round(width));
    const h = Math.max(1, Math.round(height));
    const pxCount = w * h;
    const writer = new ByteWriter(Math.max(131072, pxCount * 4 * (layers.length + 2)));

    // 1. File Header Section (26 bytes)
    writer.ascii('8BPS');
    writer.u16(1);       // Version 1 (PSD)
    writer.zeros(6);     // Reserved
    writer.u16(4);       // Channels: R, G, B, A
    writer.u32(h);       // Height
    writer.u32(w);       // Width
    writer.u16(8);       // Bits per channel
    writer.u16(3);       // Color mode: RGB

    // 2. Color Mode Data Section (empty)
    writer.u32(0);

    // 3. Image Resources Section (empty)
    writer.u32(0);

    // 4. Layer and Mask Information Section
    const layerSection = new ByteWriter(Math.max(65536, pxCount * 4 * Math.max(1, layers.length)));
    if (layers.length > 0) {
        const layerInfo = new ByteWriter(Math.max(65536, pxCount * 4 * layers.length));
        layerInfo.i16(layers.length);

        const prepared = layers.map((layer) => ({
            name: layer.name || 'Layer',
            visible: layer.visible !== false,
            opacity: Math.max(0, Math.min(255, Math.round((layer.opacity ?? 1) * 255))),
            channels: splitChannels(layer.rgba, w, h),
        }));

        const channelByteLen = 2 + pxCount; // 2-byte compression (0=raw) + pixel plane

        // Layer records (bottom-to-top per PSD spec)
        for (const layer of prepared) {
            layerInfo.i32(0); // top
            layerInfo.i32(0); // left
            layerInfo.i32(h); // bottom
            layerInfo.i32(w); // right
            layerInfo.u16(4); // 4 channels: A(-1), R(0), G(1), B(2)
            for (const chId of [-1, 0, 1, 2]) {
                layerInfo.i16(chId);
                layerInfo.u32(channelByteLen);
            }
            layerInfo.ascii('8BIM');
            layerInfo.ascii('norm'); // normal blend mode
            layerInfo.u8(layer.opacity);
            layerInfo.u8(0); // clipping base
            // Bit 1 (0x02) = hidden
            layerInfo.u8(layer.visible ? 0x00 : 0x02);
            layerInfo.u8(0); // filler

            const extra = new ByteWriter(64);
            extra.u32(0); // layer mask data length
            extra.u32(0); // layer blending ranges length
            extra.pascalName(layer.name);
            const extraBytes = extra.toUint8Array();
            layerInfo.u32(extraBytes.length);
            layerInfo.bytes(extraBytes);
        }

        // Channel image data for each layer (matching [-1, 0, 1, 2])
        for (const layer of prepared) {
            for (const plane of [layer.channels.a, layer.channels.r, layer.channels.g, layer.channels.b]) {
                layerInfo.u16(0); // raw uncompressed
                layerInfo.bytes(plane);
            }
        }

        // Pad layer info length to even boundary
        if (layerInfo.pos % 2 !== 0) layerInfo.u8(0);
        const layerInfoBytes = layerInfo.toUint8Array();
        layerSection.u32(layerInfoBytes.length);
        layerSection.bytes(layerInfoBytes);
        layerSection.u32(0); // global layer mask info length (empty)
    }
    const layerSectionBytes = layerSection.toUint8Array();
    writer.u32(layerSectionBytes.length);
    writer.bytes(layerSectionBytes);

    // 5. Image Data Section (flattened RGBA composite, raw planar R, G, B, A)
    const comp = splitChannels(compositeRgba, w, h);
    writer.u16(0); // raw uncompressed
    writer.bytes(comp.r);
    writer.bytes(comp.g);
    writer.bytes(comp.b);
    writer.bytes(comp.a);

    return new Blob([writer.toUint8Array()], { type: 'image/vnd.adobe.photoshop' });
}
