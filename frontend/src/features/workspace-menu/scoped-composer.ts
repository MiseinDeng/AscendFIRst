import type { ComposerBinding } from '../chat/chat';
import type { ComposerCitation } from '../episodes/episodes';

export interface ComposerContent {
  draft: string;
  binding?: ComposerBinding;
  reply?: number;
  citations: ComposerCitation[];
}

export interface ComposerState extends ComposerContent {
  previousDraft?: ComposerContent;
  scroll: number;
  caret?: [number, number];
  focused?: HTMLElement;
  focusKey?: string;
}

export function focusComposerState(state: ComposerState, stream?: HTMLElement, input?: HTMLTextAreaElement) {
  if (state.caret) input?.setSelectionRange(...state.caret);
  const matched = state.focusKey && [...(stream?.querySelectorAll<HTMLElement>('[data-episode-focus]') ?? [])]
    .find(element => element.dataset.episodeFocus === state.focusKey);
  const focus = state.focused?.isConnected ? state.focused : matched || input;
  const actions = focus?.closest('details');
  if (actions && focus?.matches('[data-episode-focus]') && !actions.open) actions.open = true;
  focus?.focus({ preventScroll: true });
}
