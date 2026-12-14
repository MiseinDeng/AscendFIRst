import assert from 'node:assert/strict';
import { mkdtemp, open, readFile, readdir, rename, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

const frontend = fileURLToPath(new URL('../', import.meta.url));
const web = join(frontend, '..', 'web');
const assets = ['app.js', 'style.css', 'index.html'];
const eveAssets = [...assets, 'project-intake.js'];
const retiredNames = new RegExp(['cann' + 'bot', 'auto' + 'research', 'jiu' + 'wen', 'co' + 'dex', 'lu' + 'na'].join('|'), 'i');
const lockPath = join(frontend, '.publish.lock');
const read = (directory, files) => Promise.all(files.map(name => readFile(join(directory, name))));

async function checkSource(directory) {
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) await checkSource(path);
    else if (/\.(vue|ts)$/.test(entry.name)) {
      const source = await readFile(path, 'utf8');
      assert.doesNotMatch(source, /\bv-html\b|\binnerHTML\b/i, path);
      assert.doesNotMatch(source, retiredNames, path);
      if (entry.name.endsWith('.vue')) {
        const template = source.slice(source.indexOf('<template>'), source.lastIndexOf('</template>'));
        assert.doesNotMatch(template, /\s(?:v-bind:|:)?style\s*=|\son[a-z]+\s*=/i, path);
      }
    }
  }
}

const lock = await open(lockPath, 'wx');
let output;
try {
  const eve = join(web, 'eve');
  const originalEve = await read(eve, eveAssets);
  await checkSource(join(frontend, 'src'));
  output = await mkdtemp(join(frontend, '.build-'));
  await build({ root: frontend, configLoader: 'runner', build: { outDir: output } });
  assert.deepEqual((await readdir(output)).sort(), [...assets].sort());
  const [script, css, page] = await read(output, assets);
  const html = page.toString();
  assert.match(html, /<script\b[^>]*\bsrc="\.\/app\.js"[^>]*><\/script>/i);
  assert.match(html, /<link\b[^>]*\bhref="\.\/style\.css"[^>]*>/i);
  assert.equal((html.match(/<script\b/gi) ?? []).length, 1);
  assert.doesNotMatch(html, /<style\b|\s(?:style|on[a-z]+)\s*=|unsafe-inline/i);
  assert.doesNotMatch(`${html}\n${script}\n${css}`, retiredNames);
  assert.deepEqual(await read(eve, eveAssets), originalEve);

  const existing = await Promise.all(assets.map(async name => {
    try { return await readFile(join(web, name)); }
    catch (error) { if (error.code !== 'ENOENT') throw error; return null; }
  }));
  const published = [];
  try {
    for (const [index, name] of assets.entries()) {
      await rename(join(output, name), join(web, name));
      published.push(index);
    }
  } catch (error) {
    for (const index of published.reverse()) {
      const target = join(web, assets[index]);
      if (existing[index] === null) await rm(target);
      else {
        const backup = join(output, assets[index]);
        await writeFile(backup, existing[index]);
        await rename(backup, target);
      }
    }
    throw error;
  }
} finally {
  try {
    if (output) await rm(output, { recursive: true, force: true });
  } finally {
    await lock.close();
    await rm(lockPath);
  }
}
