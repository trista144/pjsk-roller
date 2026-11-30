/* Exact fixed-color, four-connected background removal. No DOM or I/O. */
(() => {
  "use strict";

  const MAX_COLORS = 64;
  const HEX_COLOR = /^#[0-9a-f]{6}$/i;

  function normalizeColors(colors, max = MAX_COLORS) {
    if (!Number.isInteger(max) || max < 0 || max > MAX_COLORS) {
      throw new RangeError("背景颜色数量上限必须是 0 至 64 的整数。");
    }
    if (!Array.isArray(colors)) throw new TypeError("背景颜色必须是颜色数组。");
    const unique = new Set();
    for (const value of colors) {
      if (typeof value !== "string" || !HEX_COLOR.test(value.trim())) {
        throw new TypeError("背景颜色必须使用六位十六进制格式，例如 #ffffff。");
      }
      unique.add(value.trim().toLowerCase());
      if (unique.size > max) throw new RangeError(`最多可选择 ${max} 种背景颜色。`);
    }
    return [...unique];
  }

  function imageShape(imageData) {
    if (!imageData || !(imageData.data instanceof Uint8ClampedArray)) {
      throw new TypeError("图片必须包含 Uint8ClampedArray 像素数据。");
    }
    const { data, width, height } = imageData;
    const size = width * height;
    if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width < 1 || height < 1
        || !Number.isSafeInteger(size) || size > 0xffffffff || data.length !== size * 4) {
      throw new RangeError("图片尺寸与 RGBA 像素数据不一致。");
    }
    return { data, width, height, size };
  }

  function channelMasks(colors, tolerance) {
    // Each bit represents ONE fixed seed. Intersecting R/G/B masks therefore
    // cannot accidentally mix the red of one seed with the blue of another.
    // The second 256-entry bank represents seeds 32–63; total storage is 6 KiB.
    const red = new Uint32Array(512);
    const green = new Uint32Array(512);
    const blue = new Uint32Array(512);
    const channels = [red, green, blue];
    colors.forEach((color, index) => {
      const offset = index < 32 ? 0 : 256;
      const bit = (1 << (index & 31)) >>> 0;
      for (let channel = 0; channel < 3; channel += 1) {
        const value = parseInt(color.slice(1 + channel * 2, 3 + channel * 2), 16);
        const low = Math.max(0, Math.ceil(value - tolerance));
        const high = Math.min(255, Math.floor(value + tolerance));
        const mask = channels[channel];
        for (let candidate = low; candidate <= high; candidate += 1) mask[offset + candidate] |= bit;
      }
    });
    return { red, green, blue };
  }

  function flood(imageData, colors, tolerance) {
    const { data, width, height, size } = imageShape(imageData);
    const fixedColors = normalizeColors(colors);
    if (typeof tolerance !== "number" || !Number.isFinite(tolerance) || tolerance < 0 || tolerance > 255) {
      throw new RangeError("背景颜色容差必须是 0 至 255 之间的有限数值。");
    }
    const { red, green, blue } = channelMasks(fixedColors, tolerance);
    const eligible = new Uint8Array(size);
    const removed = new Uint8Array(size);
    const queue = new Uint32Array(size);
    let eligibleVisiblePixels = 0;
    let removedVisiblePixels = 0;
    for (let pixel = 0, i = 0; pixel < size; pixel += 1, i += 4) {
      if (data[i + 3] === 0) {
        eligible[pixel] = 1;
        continue;
      }
      const r = data[i], g = data[i + 1], b = data[i + 2];
      if (((red[r] & green[g] & blue[b])
          | (red[r + 256] & green[g + 256] & blue[b + 256])) !== 0) {
        eligible[pixel] = 1;
        eligibleVisiblePixels += 1;
      }
    }
    let head = 0;
    let tail = 0;
    const push = (pixel) => {
      if (eligible[pixel] === 0) return;
      // Mark when enqueued, so every pixel enters the bounded queue once.
      eligible[pixel] = 0;
      removed[pixel] = 1;
      queue[tail++] = pixel;
      if (data[pixel * 4 + 3] !== 0) removedVisiblePixels += 1;
    };
    for (let x = 0; x < width; x += 1) {
      push(x);
      push((height - 1) * width + x);
    }
    for (let y = 0; y < height; y += 1) {
      push(y * width);
      push(y * width + width - 1);
    }
    while (head < tail) {
      const pixel = queue[head++];
      const x = pixel % width;
      if (x > 0) push(pixel - 1);
      if (x + 1 < width) push(pixel + 1);
      if (pixel >= width) push(pixel - width);
      if (pixel + width < size) push(pixel + width);
    }
    return { removed, removedVisiblePixels, eligibleVisiblePixels };
  }

  function edgeColors(imageData) {
    const { data, width, height } = imageShape(imageData);
    const positions = [
      [2, 2], [width - 3, 2], [2, height - 3], [width - 3, height - 3],
      [Math.floor(width / 2), 2], [Math.floor(width / 2), height - 3],
      [2, Math.floor(height / 2)], [width - 3, Math.floor(height / 2)],
    ];
    const colors = [];
    for (const [rawX, rawY] of positions) {
      const x = Math.max(0, Math.min(width - 1, rawX));
      const y = Math.max(0, Math.min(height - 1, rawY));
      const i = (y * width + x) * 4;
      if (data[i + 3] === 0) continue;
      colors.push("#" + [data[i], data[i + 1], data[i + 2]].map(value => value.toString(16).padStart(2, "0")).join(""));
    }
    return normalizeColors(colors);
  }

  function apply(imageData, removed) {
    const { data, width, height, size } = imageShape(imageData);
    if (!(removed instanceof Uint8Array) || removed.length !== size) {
      throw new TypeError("背景删除范围必须是与图片尺寸一致的 Uint8Array。");
    }
    const result = new Uint8ClampedArray(data);
    for (let pixel = 0, i = 0; pixel < size; pixel += 1, i += 4) {
      if (removed[pixel]) {
        result[i] = 0; result[i + 1] = 0; result[i + 2] = 0; result[i + 3] = 0;
      }
    }
    return new ImageData(result, width, height);
  }

  window.GlyphFlowBackground = Object.freeze({ normalizeColors, flood, edgeColors, apply });
})();
