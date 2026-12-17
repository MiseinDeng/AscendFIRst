interface Hunk {
  left: number;
  right: number;
  before: number;
  after: number;
}

export interface ChangedFile {
  path: string;
  kind: string;
  start: number;
  end: number;
  added: number;
  removed: number;
}

const binaryMarker = 'Binary file changed: ';

function headerPath(header: string | undefined, marker: string, prefix: string) {
  if (!header?.startsWith(marker)) return;
  const path = header.slice(marker.length);
  if (path === '/dev/null' || (path.startsWith(prefix) && path.length > prefix.length)) return path;
}

function filePaths(oldHeader: string | undefined, newHeader: string | undefined) {
  const before = headerPath(oldHeader, '--- ', 'a/');
  const after = headerPath(newHeader, '+++ ', 'b/');
  if (before && after && (before !== '/dev/null' || after !== '/dev/null')) return { before, after };
}

function hunkAt(line: string): Hunk | undefined {
  const match = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(line);
  if (!match) return;
  const left = Number(match[1]);
  const right = Number(match[3]);
  const before = Number(match[2] ?? 1);
  const after = Number(match[4] ?? 1);
  if (Number.isSafeInteger(left + before) && Number.isSafeInteger(right + after)) {
    return { left, right, before, after };
  }
}

function takeLine(hunk: Hunk | undefined, line: string) {
  const prefix = line[0];
  if (!hunk || (prefix !== ' ' && prefix !== '+' && prefix !== '-')) return;
  const before = prefix === '+' ? 0 : 1;
  const after = prefix === '-' ? 0 : 1;
  if (hunk.before < before || hunk.after < after) return;
  hunk.before -= before;
  hunk.after -= after;
  return prefix;
}

export function diffRows(lines: readonly string[]) {
  const start = filePaths(lines[0], lines[1]) ? 2 : 0;
  let hunk: Hunk | undefined;
  return lines.slice(start).map(text => {
    if (hunk && text.startsWith('\\ ')) return { text, type: 'note' };
    const prefix = takeLine(hunk, text);
    if (hunk && prefix) {
      return { text: text.slice(1), prefix, type: prefix === '+' ? 'add' : prefix === '-' ? 'remove' : 'context',
        left: prefix === '+' ? '' : hunk.left++, right: prefix === '-' ? '' : hunk.right++ };
    }
    hunk = hunkAt(text);
    return { text, type: hunk ? 'hunk' : 'note' };
  });
}

export function splitRunDiff(diff: string | null) {
  const lines = diff ? diff.replace(/\n$/, '').split('\n') : [];
  const files: ChangedFile[] = [];
  let file: ChangedFile | undefined;
  let hunk: Hunk | undefined;
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (file && hunk) {
      const prefix = takeLine(hunk, line);
      if (prefix || line.startsWith('\\ ')) {
        if (prefix === '+') file.added++;
        if (prefix === '-') file.removed++;
        file.end = index + 1;
        continue;
      }
      hunk = undefined;
    }
    if (line.startsWith(binaryMarker) && line.length > binaryMarker.length) {
      files.push({ path: line.slice(binaryMarker.length), kind: '二进制变动', start: index, end: index,
        added: 0, removed: 0 });
      file = undefined;
      continue;
    }
    // Python's difflib emits the two file headers consecutively. Inside a
    // hunk those same prefixes can be literal contents of changed lines.
    const paths = filePaths(line, lines[index + 1]);
    if (paths) {
      const { before, after } = paths;
      const kind = before === '/dev/null' ? '新增' : after === '/dev/null' ? '删除' : '修改';
      file = { path: (after === '/dev/null' ? before : after).slice(2), kind, start: index, end: index + 2,
        added: 0, removed: 0 };
      files.push(file);
      index++;
      continue;
    }
    if (!file) {
      file = { path: '原始差异', kind: '', start: index, end: index, added: 0, removed: 0 };
      files.push(file);
    }
    file.end = index + 1;
    hunk = hunkAt(line);
  }
  return { lines, files };
}
