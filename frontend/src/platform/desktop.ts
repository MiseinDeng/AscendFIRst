export interface DesktopEvent {
  id: string;
  event: Intent;
  payload: unknown;
}

type Intent = typeof intents[number];
type Ephemeral = 'desktop://error' | 'desktop://drag-hover' | 'desktop://drag-drop';
type WindowControls = {
  minimize(): Promise<void>;
  isMaximized(): Promise<boolean>;
  toggleMaximize(): Promise<void>;
  hide(): Promise<void>;
};
type Invoke = <T>(command: string, args?: Record<string, unknown>) => Promise<T>;
type Listen = (event: string, handler: (event: { payload: unknown }) => void) => Promise<() => void>;
const intents = ['desktop://open-new-task', 'desktop://open-engine-diagnostics', 'desktop://focus-task',
  'desktop://confirm-stop-all-quit'] as const;
const journal = 'ascendfirst.desktop.events.handled';

declare global {
  interface Window {
    __TAURI__?: {
      core?: { invoke: Invoke };
      event?: { listen: Listen };
      window?: { getCurrentWindow(): WindowControls };
    };
    __TAURI_INTERNALS__?: { invoke?: Invoke };
  }
}

export function rememberDesktopIntake(payload: unknown): boolean {
  try {
    sessionStorage.setItem('ascendfirst.desktop.intake', JSON.stringify(payload));
    return true;
  } catch { return false; }
}

export function localPath(path: string): boolean {
  return path.length <= 4096 && !/[\u0000-\u001f]/.test(path) &&
    (/^[a-z]:[\\/][^\\/]/i.test(path) || /^\/(?!\/)/.test(path));
}

export class DesktopHost {
  private readonly bridge = window.__TAURI__?.core?.invoke ?? window.__TAURI_INTERNALS__?.invoke;
  private readonly subscriptions = new Set<Promise<() => void>>();
  private replay?: () => Promise<void>;
  readonly available = typeof this.bridge === 'function';
  readonly controls = window.__TAURI__?.window?.getCurrentWindow();

  invoke<T>(command: string, args?: Record<string, unknown>): Promise<T> {
    if (!this.bridge) return Promise.reject(new Error('桌面接口不可用。'));
    return this.bridge<T>(command, args);
  }

  path(): string { return this.available ? '/index.html' : '/'; }

  listenEphemeral(event: Ephemeral, handle: (payload: unknown) => void) {
    const listen = window.__TAURI__?.event?.listen;
    if (this.available && listen) {
      const subscription = listen(event, ({ payload }) => handle(payload));
      this.subscriptions.add(subscription);
      void subscription.catch(() => {});
    }
  }

  async listenIntents(handle: (event: DesktopEvent) => boolean) {
    const listen = window.__TAURI__?.event?.listen;
    if (!this.available || !listen) return;
    if (this.replay) return this.replay();
    const accepted = new Set<string>();
    try {
      const stored: unknown = JSON.parse(sessionStorage.getItem(journal) ?? '[]');
      if (Array.isArray(stored)) for (const key of stored) if (typeof key === 'string') accepted.add(key);
    } catch { /* This page still deduplicates without session storage. */ }
    let deliveries = Promise.resolve();
    const deliver = (input: unknown) => {
      const envelope = input as DesktopEvent | null;
      if (typeof envelope?.id !== 'string' || !intents.includes(envelope.event)) return;
      deliveries = deliveries.then(async () => {
        if (!accepted.has(envelope.id)) {
          if (!handle(envelope)) return;
          accepted.add(envelope.id);
          try { sessionStorage.setItem(journal, JSON.stringify([...accepted].slice(-64))); }
          catch { /* The acknowledgement can still complete. */ }
        }
        await this.invoke('desktop_ack_event', { id: envelope.id });
      }).catch(() => {});
    };
    let initial: DesktopEvent[] | undefined = [];
    const subscriptions = intents.map(event => listen(event, ({ payload }) => {
      if (initial && /^\d+$/.test((payload as DesktopEvent | null)?.id ?? '')) initial.push(payload as DesktopEvent);
      else deliver(payload);
    }));
    for (const subscription of subscriptions) this.subscriptions.add(subscription);
    const replay = async () => {
      let events: DesktopEvent[] = [];
      try {
        await Promise.all(subscriptions);
        events = await this.invoke<DesktopEvent[]>('desktop_events_ready');
      } finally {
        const batch = [...events, ...(initial ?? [])];
        initial = undefined;
        if (this.replay === replay) {
          batch.sort((a, b) => a.id.length - b.id.length || a.id.localeCompare(b.id));
          for (const envelope of batch) deliver(envelope);
        }
      }
    };
    this.replay = replay;
    await replay();
  }

  async stopListening() {
    this.replay = undefined;
    const subscriptions = [...this.subscriptions];
    this.subscriptions.clear();
    await Promise.allSettled(subscriptions.map(subscription => subscription.then(unlisten => unlisten())));
  }
}

export const desktop = new DesktopHost();
