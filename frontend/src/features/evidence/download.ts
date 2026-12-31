import type { Connection } from '../../api/workspace';
import { isWorkspaceId } from '../../api/ids';

export interface DeliveryReference {
  href: string;
  sha256: string;
  filename?: string;
}

export const sha256Pattern = /^[0-9a-f]{64}$/;
const deliveryPath = /^\/api\/tickets\/[0-9a-f]{32}\/(?:delivery|deliveries\/[0-9a-f]{32})$/;

export function isDeliveryReference(reference: unknown): reference is DeliveryReference {
  if (!reference || typeof reference !== 'object') return false;
  const { href, sha256, filename } = reference as Partial<DeliveryReference>;
  return typeof href === 'string' && deliveryPath.test(href)
    && typeof sha256 === 'string' && sha256Pattern.test(sha256)
    && (filename === undefined || typeof filename === 'string');
}

export function ticketDeliveryReference(ticketId: string, deliveryId: string | null, digest: string): DeliveryReference {
  if (!isWorkspaceId(ticketId) || (deliveryId !== null && !isWorkspaceId(deliveryId)) || !sha256Pattern.test(digest)) {
    throw new Error('工单、交付编号或 SHA-256 无效。');
  }
  const path = deliveryId === null ? 'delivery' : 'deliveries/' + deliveryId;
  return { href: '/api/tickets/' + ticketId + '/' + path, sha256: digest,
    filename: `交付-${ticketId}-${deliveryId ?? digest.slice(0, 12)}.zip` };
}

function safeFilename(header: string | null, fallback = '工单交付.zip'): string {
  const encoded = header?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  let name = header?.match(/filename="([^"]+)"/i)?.[1] ?? fallback;
  if (encoded) {
    try { name = decodeURIComponent(encoded); } catch { /* Keep the recorded filename. */ }
  }
  return name.split(/[\\/]/).pop()?.replace(/[\u0000-\u001f\u007f]/g, '') || fallback;
}

async function fetchArchive(connection: Connection, href: string): Promise<Response> {
  const response = await fetch(connection.origin + href, {
    headers: { 'X-Workspace-Token': connection.token },
    redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(120000),
  });
  if (response.status !== 200) {
    const payload = await response.json().catch(() => null);
    throw new Error(typeof payload?.error === 'string' ? payload.error : '下载失败（HTTP ' + response.status + '）');
  }
  return response;
}

async function checkedZip(response: Response, sha256: string, error: string): Promise<Blob> {
  const bytes = await response.arrayBuffer();
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  const actual = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
  if (actual !== sha256) throw new Error(error);
  return new Blob([bytes], { type: 'application/zip' });
}

export async function fetchVerifiedDelivery(
  connection: Connection, reference: DeliveryReference,
): Promise<{ blob: Blob; filename: string }> {
  if (!isDeliveryReference(reference)) throw new Error('交付编号或 SHA-256 无效。');
  const response = await fetchArchive(connection, reference.href);
  if (response.headers.get('ETag') !== '"' + reference.sha256 + '"') {
    throw new Error('服务器的交付指纹与工单记录不符。');
  }
  const blob = await checkedZip(response, reference.sha256, '下载文件的 SHA-256 与工单记录不同。');
  const filename = reference.filename
    ? safeFilename(null, reference.filename)
    : safeFilename(response.headers.get('Content-Disposition'));
  return { blob, filename };
}

async function fetchRunArchive(connection: Connection, ticketId: string, runId: string, kind: 'source' | 'champion') {
  if (!isWorkspaceId(ticketId) || !isWorkspaceId(runId)) throw new Error('工单或运行编号无效。');
  const label = kind === 'champion' ? '冠军版本' : '候选源码';
  const response = await fetchArchive(connection, `/api/tickets/${ticketId}/runs/${runId}/${kind}.zip`);
  if (response.headers.get('Content-Type')?.split(';', 1)[0].trim().toLowerCase() !== 'application/zip') {
    throw new Error(`工作台未返回${label} ZIP。`);
  }
  const digest = response.headers.get('ETag')?.match(/^"([0-9a-f]{64})"$/)?.[1];
  if (!digest) throw new Error(`工作台未提供${label}归档的 SHA-256。`);
  const blob = await checkedZip(response, digest, `${label} ZIP 的 SHA-256 与服务器返回的指纹不符。`);
  return { blob, filename: `${label}-${runId}.zip` };
}

export function fetchVerifiedRunSource(connection: Connection, ticketId: string, runId: string) {
  return fetchRunArchive(connection, ticketId, runId, 'source');
}

export function fetchVerifiedChampion(connection: Connection, ticketId: string, runId: string) {
  return fetchRunArchive(connection, ticketId, runId, 'champion');
}

export function saveDownload({ blob, filename }: { blob: Blob; filename: string }) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  try { link.click(); }
  finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
}

export async function downloadDelivery(connection: Connection, reference: DeliveryReference): Promise<void> {
  saveDownload(await fetchVerifiedDelivery(connection, reference));
}

export async function downloadRunSource(connection: Connection, ticketId: string, runId: string): Promise<void> {
  saveDownload(await fetchVerifiedRunSource(connection, ticketId, runId));
}
