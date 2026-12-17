// Reveal just the newly opened detail. Keep its heading visible when it
// cannot fit, and leave the page and other scrollable panels untouched.
export function revealInFeed(item?: HTMLElement | null) {
  const feed = item?.closest<HTMLElement>('.web-feed');
  if (!item || !feed?.clientHeight) return;
  const box = item.getBoundingClientRect();
  const view = feed.getBoundingClientRect();
  if (box.top < view.top - 2 || box.top >= view.bottom) return;
  const offset = Math.min(box.top - view.top - 10, box.bottom - view.bottom + 12);
  if (offset > 0) feed.scrollTop += Math.ceil(offset);
}
