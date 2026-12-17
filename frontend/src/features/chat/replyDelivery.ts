import { request, type Connection } from '../../api/workspace';
import { downloadDelivery, sha256Pattern, ticketDeliveryReference } from '../evidence/download';

const deliveryPath = '/api/tickets/([0-9a-f]{32})/deliveries/([0-9a-f]{32})';
const exactDelivery = new RegExp(`^${deliveryPath}$`);
const bareDelivery = new RegExp(
  `(?<=^|[\\s(（\\[【<《“‘「『：，、])${deliveryPath}(?=$|[\\s)）\\]】>》”’」』。，！？、；]|[,.!;](?=$|\\s))`, 'gu');

function matchDelivery(href: string) {
  const match = exactDelivery.exec(href);
  return match?.[0] === href ? match : undefined;
}

export function isReplyDelivery(href: string): boolean {
  return !!matchDelivery(href);
}

export function replyDeliveryLinks(text: string) {
  return text.matchAll(bareDelivery);
}

interface TicketDeliveries {
  id: string;
  deliveries?: { id: string; ticket_id: string; digest: string }[];
}

export async function downloadReplyDelivery(connection: Connection, href: string, signal: AbortSignal) {
  const match = matchDelivery(href);
  if (!match) throw new Error('交付链接无效。');
  const [, ticketId, deliveryId] = match;
  const ticket = await request<TicketDeliveries>(`/tickets/${ticketId}`, connection, undefined, { signal });
  const delivery = ticket?.id === ticketId && Array.isArray(ticket.deliveries)
    ? ticket.deliveries.find(item => item?.id === deliveryId && item.ticket_id === ticketId)
    : undefined;
  if (!delivery || typeof delivery.digest !== 'string' || !sha256Pattern.test(delivery.digest)) {
    throw new Error('无法核对该工单的交付版本。');
  }
  if (signal.aborted) return;
  await downloadDelivery(connection, ticketDeliveryReference(ticketId, deliveryId, delivery.digest));
}
