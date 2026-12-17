const { mkdir, readFile, writeFile } = require('node:fs/promises');
const { join, resolve } = require('node:path');
const { parseArgs } = require('node:util');

const BRAND_DIR = join(__dirname, '..', '..', 'frontend', 'src', 'brand');
const FRAME_SIZES = [16, 20, 24, 28, 32, 36, 40, 48, 64, 96];
const DIB_HEADER_SIZE = 40;
const ICO_HEADER_SIZE = 6;
const ICO_ENTRY_SIZE = 16;
const USAGE = [
  'node tools/windows/generate_tray_icons.cjs --check',
  'node tools/windows/generate_tray_icons.cjs --out-dir <新目录>',
].join('\n');

function encodeFrame(rgba, size) {
  const colorBytes = size * size * 4;
  const maskStride = Math.ceil(size / 32) * 4;
  const maskOffset = DIB_HEADER_SIZE + colorBytes;
  const frame = Buffer.alloc(maskOffset + maskStride * size);
  frame.writeUInt32LE(DIB_HEADER_SIZE, 0);
  frame.writeInt32LE(size, 4);
  frame.writeInt32LE(2 * size, 8); // DIB height includes the 1-bit AND mask.
  frame.writeUInt16LE(1, 12);
  frame.writeUInt16LE(32, 14);
  frame.writeUInt32LE(colorBytes, 20);

  // Windows stores BGRA pixels and mask rows from bottom to top.
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const source = 4 * ((size - 1 - y) * size + x);
      const target = DIB_HEADER_SIZE + 4 * (y * size + x);
      frame[target] = rgba[source + 2];
      frame[target + 1] = rgba[source + 1];
      frame[target + 2] = rgba[source];
      frame[target + 3] = rgba[source + 3];
      if (rgba[source + 3] === 0) {
        const maskByte = maskOffset + y * maskStride + Math.floor(x / 8);
        frame[maskByte] |= 0x80 >> (x % 8);
      }
    }
  }
  return frame;
}

async function renderIcon(sharp, suffix) {
  const source = join(BRAND_DIR, `B-Symbol${suffix}.svg`);
  const directory = Buffer.alloc(ICO_HEADER_SIZE + FRAME_SIZES.length * ICO_ENTRY_SIZE);
  directory.writeUInt16LE(1, 2);
  directory.writeUInt16LE(FRAME_SIZES.length, 4);

  const frames = [];
  let offset = directory.length;
  for (const [index, size] of FRAME_SIZES.entries()) {
    const rgba = await sharp(source, { density: 288 })
      .resize(size, size, { fit: 'contain', background: { r: 0, g: 0, b: 0, alpha: 0 } })
      .ensureAlpha()
      .raw()
      .toBuffer();
    const frame = encodeFrame(rgba, size);
    const entry = ICO_HEADER_SIZE + index * ICO_ENTRY_SIZE;
    directory[entry] = directory[entry + 1] = size;
    directory.writeUInt16LE(1, entry + 4);
    directory.writeUInt16LE(32, entry + 6);
    directory.writeUInt32LE(frame.length, entry + 8);
    directory.writeUInt32LE(offset, entry + 12);
    frames.push(frame);
    offset += frame.length;
  }
  return { name: `Tray-B${suffix}.ico`, data: Buffer.concat([directory, ...frames]) };
}

async function main() {
  const { values } = parseArgs({
    options: { check: { type: 'boolean' }, 'out-dir': { type: 'string' }, help: { type: 'boolean' } },
  });
  if (values.help || process.argv.length === 2) {
    console.log(USAGE);
    return;
  }
  const outputDir = values['out-dir'];
  if (Boolean(values.check) === Boolean(outputDir)) {
    throw new Error(USAGE);
  }

  const sharp = require('sharp');
  const icons = await Promise.all(['', '-reverse'].map(suffix => renderIcon(sharp, suffix)));
  if (values.check) {
    for (const { name, data } of icons) {
      const existing = await readFile(join(__dirname, name));
      if (existing.equals(data)) {
        console.log(`${name} 字节一致`);
      } else {
        console.error(`${name} 与生成结果不一致`);
        process.exitCode = 1;
      }
    }
    return;
  }

  const destination = resolve(outputDir);
  await mkdir(destination);
  for (const { name, data } of icons) {
    const target = join(destination, name);
    await writeFile(target, data, { flag: 'wx' });
    console.log(target);
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
