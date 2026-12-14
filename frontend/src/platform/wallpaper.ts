import { computed, onScopeDispose, ref, watch, type Ref } from 'vue';
import { messageFor, request, type Connection } from '../api/workspace';
import { desktop, localPath } from './desktop';

const extensions = ['png', 'jpg', 'jpeg', 'webp', 'gif', 'avif'];
const mimeTypes = ['image/png', 'image/jpeg', 'image/webp', 'image/gif', 'image/avif'];
const maximum = 16 * 1024 * 1024;
const supported = '请选择单张 PNG、JPEG、WebP、GIF 或 AVIF 图片。';
export const wallpaperAccept = mimeTypes.join(',');

interface WallpaperMeta {
  has_wallpaper: boolean;
  url: string;
  content_type?: string;
  bytes?: number;
}

function imageExtension(name: string) {
  return extensions.includes(name.slice(name.lastIndexOf('.') + 1).toLowerCase()) && name.includes('.');
}

function imageFile(file?: File) {
  return Boolean(file && (file.type ? mimeTypes.includes(file.type) : imageExtension(file.name)));
}

function nativeImage(payload: unknown): string | undefined {
  const drop = payload as { paths?: unknown; is_directory?: unknown } | null;
  if (drop?.is_directory === true || !Array.isArray(drop?.paths) || drop.paths.length !== 1) return;
  const path: unknown = drop.paths[0];
  if (typeof path === 'string' && localPath(path) && imageExtension(path)) return path;
}

async function uploadFile(connection: Connection, file: File, signal: AbortSignal): Promise<WallpaperMeta> {
  if (!imageFile(file) || !file.size) throw new Error(supported);
  if (file.size > maximum) throw new Error('壁纸图片不能超过 16 MB。');
  const response = await fetch(`${connection.origin}/api/ui/wallpaper`, {
    method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store',
    signal: AbortSignal.any([signal, AbortSignal.timeout(20000)]), body: file,
    headers: { 'Content-Type': 'application/octet-stream', 'X-Workspace-Token': connection.token },
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(typeof payload?.error === 'string' ? payload.error : `无法保存壁纸（HTTP ${response.status}）。`);
  }
  return response.json();
}

async function loadImage(connection: Connection, meta: WallpaperMeta, signal: AbortSignal) {
  if (!/^\/api\/ui\/wallpaper\?v=[a-f0-9]{12}$/.test(meta.url) ||
      !mimeTypes.includes(meta.content_type ?? '') || !Number.isInteger(meta.bytes) ||
      !meta.bytes || meta.bytes > maximum || meta.bytes < 1) throw new Error('工作区返回了无效的壁纸信息。');
  const response = await fetch(`${connection.origin}${meta.url}`, {
    credentials: 'omit', redirect: 'error', cache: 'no-store',
    signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
    headers: { 'X-Workspace-Token': connection.token },
  });
  if (!response.ok || response.headers.get('Content-Type') !== meta.content_type) {
    throw new Error('无法读取已保存的壁纸。');
  }
  const image = await response.blob();
  if (image.size !== meta.bytes) throw new Error('壁纸已变化，请重连工作区后重试。');
  const url = URL.createObjectURL(image);
  try {
    const check = new Image();
    check.src = url;
    await check.decode();
    signal.throwIfAborted();
    return url;
  } catch (error) {
    URL.revokeObjectURL(url);
    signal.throwIfAborted();
    throw new Error('无法显示已保存的壁纸图片。', { cause: error });
  }
}

export function useWallpaper(connection: Ref<Connection | undefined>) {
  const url = ref('');
  const hasWallpaper = ref(false);
  const busy = ref(false);
  const error = ref('');
  const available = computed(() => Boolean(connection.value));
  let operation: AbortController | undefined;

  function apply(next = '') {
    const previous = url.value;
    url.value = next;
    if (previous) URL.revokeObjectURL(previous);
  }

  async function update(current: Connection, meta: WallpaperMeta, signal: AbortSignal) {
    signal.throwIfAborted();
    hasWallpaper.value = meta.has_wallpaper === true;
    const next = hasWallpaper.value ? await loadImage(current, meta, signal) : '';
    if (signal.aborted) {
      if (next) URL.revokeObjectURL(next);
      signal.throwIfAborted();
    }
    apply(next);
  }

  watch(connection, (current, previous, cleanup) => {
    const restore = new AbortController();
    operation = restore;
    if (current?.id !== previous?.id) {
      apply();
      hasWallpaper.value = false;
    }
    busy.value = false;
    error.value = '';
    if (current) {
      void request<WallpaperMeta>('/ui/wallpaper/meta', current, undefined, { signal: restore.signal })
        .then(meta => update(current, meta, restore.signal))
        .catch(cause => { if (!restore.signal.aborted) error.value = messageFor(cause); });
    }
    cleanup(() => operation?.abort());
  }, { immediate: true });
  onScopeDispose(() => apply());

  async function save(write: (current: Connection, signal: AbortSignal) => Promise<WallpaperMeta | undefined>) {
    if (busy.value) return false;
    const current = connection.value;
    if (!current) { error.value = '请连接工作区后再设置壁纸。'; return false; }
    operation?.abort();
    const work = new AbortController();
    operation = work;
    busy.value = true;
    error.value = '';
    try {
      const meta = await write(current, work.signal);
      await update(current, meta ?? await request<WallpaperMeta>('/ui/wallpaper/meta', current, undefined,
        { signal: work.signal }), work.signal);
      return !work.signal.aborted;
    } catch (cause) {
      if (!work.signal.aborted) error.value = messageFor(cause);
      return false;
    } finally {
      if (operation === work) busy.value = false;
    }
  }

  function savePath(current: Connection, signal: AbortSignal, path: string) {
    if (!desktop.available || !nativeImage({ paths: [path] })) throw new Error(supported);
    return request<WallpaperMeta>('/desktop/wallpaper-from-path', current, { path }, { signal, timeout: 20000 });
  }

  function pickNative() {
    return save(async (current, signal) => {
      const path = await desktop.invoke<string | null>('desktop_pick_file', {
        title: '选择背景图片', filters: [{ name: '背景图片', extensions }],
      });
      signal.throwIfAborted();
      return path ? savePath(current, signal, path) : undefined;
    });
  }

  function clear() {
    return save((current, signal) => request<WallpaperMeta>('/ui/wallpaper/clear', current, {}, { signal }));
  }

  function upload(file: File) { return save((current, signal) => uploadFile(current, file, signal)); }

  async function dropNative(payload: unknown) {
    const path = nativeImage(payload);
    if (path) return save((current, signal) => savePath(current, signal, path));
    error.value = supported;
    return false;
  }

  function acceptsBrowserDrop(transfer: DataTransfer) {
    return transfer.files.length === 1 && imageFile(transfer.files[0]);
  }

  async function dropBrowser(transfer: DataTransfer) {
    if (acceptsBrowserDrop(transfer)) return upload(transfer.files[0]);
    error.value = supported;
    return false;
  }

  return { url, hasWallpaper, busy, error, available, upload, clear, pickNative,
    acceptsNativeDrop: (payload: unknown) => Boolean(nativeImage(payload)), dropNative, acceptsBrowserDrop, dropBrowser };
}

export type Wallpaper = ReturnType<typeof useWallpaper>;
