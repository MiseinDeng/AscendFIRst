export interface Preferences {
  version: 1;
  theme: 'system' | 'light' | 'dark';
  reading: 'comfortable' | 'compact';
}
type Patch = Partial<Omit<Preferences, 'version'>>;
const defaults: Preferences = { version: 1, theme: 'system', reading: 'comfortable' };
const key = 'ascendfirst.shell.appearance';
const workspaceKey = 'ascendfirst.shell.workspace';

function parse(raw: string | null): Preferences {
  try {
    const value = JSON.parse(raw ?? 'null') as Partial<Preferences> | null;
    if (value?.version !== 1) return { ...defaults };
    return {
      ...defaults,
      theme: value.theme === 'light' || value.theme === 'dark' ? value.theme : defaults.theme,
      reading: value.reading === 'compact' ? 'compact' : defaults.reading,
    };
  } catch { return { ...defaults }; }
}

export function cachedPreferences(): Preferences {
  try {
    const saved = localStorage.getItem(key);
    const id = localStorage.getItem(workspaceKey);
    return parse(saved ?? (id ? localStorage.getItem('ascendfirst.shell.saved.' + id) : null));
  } catch { return { ...defaults }; }
}

export function savePreferences(current: Preferences, patch: Patch): Preferences {
  const configured = parse(JSON.stringify({ ...current, ...patch }));
  try { localStorage.setItem(key, JSON.stringify(configured)); }
  catch { /* Preferences remain active for the current window. */ }
  return configured;
}
