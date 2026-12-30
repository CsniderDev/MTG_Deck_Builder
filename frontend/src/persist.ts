import type {
  AdviceState,
  DeckFormMode,
  DeckFormValues,
  DeckResponse,
  ExistingDeckFormValues,
  InspirationDraft,
  MagicCard,
} from './types';

/**
 * The app's working state, saved in this browser so a refresh or a closed tab doesn't
 * lose it: both forms (including text not submitted yet), the current deck revision,
 * the library before the last revision (for "Revert this swap") and the draft change
 * request. In-flight requests are not saved - they are cancelled when the page unloads.
 */
export type SavedSession =
  | { mode: 'build'; values: DeckFormValues }
  | { mode: 'existing'; values: ExistingDeckFormValues };

export interface SavedState {
  workflow: DeckFormMode;
  buildForm: Partial<ExistingDeckFormValues> | null;
  existingForm: Partial<ExistingDeckFormValues> | null;
  /** The inspiration tab: the idea, bracket, budget, suggested commanders and the pick. */
  inspiration: InspirationDraft | null;
  session: SavedSession | null;
  deck: DeckResponse | null;
  previousLibrary: MagicCard[] | null;
  changeRequest: string;
  /** The upgrade budget typed for the next revision. */
  revampBudget: string;
  /** Cards picked to cut in the next revision. */
  selectedCuts: string[];
  /** The existing-deck tab's suggestions and the cards picked from them. */
  advice: AdviceState | null;
}

export const STORAGE_KEY = 'mtg_deck_forge_state_v1';

export const EMPTY_STATE: SavedState = {
  workflow: 'build',
  buildForm: null,
  existingForm: null,
  inspiration: null,
  session: null,
  deck: null,
  previousLibrary: null,
  changeRequest: '',
  revampBudget: '',
  selectedCuts: [],
  advice: null,
};

function withoutToken<T extends { turnstile_token?: string } | null>(values: T): T {
  /** Human-verification tokens are single-use; never store or restore one. */
  if (!values) return values;
  const { turnstile_token: _unused, ...rest } = values;
  return rest as T;
}

function validAdvice(raw: unknown): AdviceState | null {
  /** Saved suggestions, or null when missing or from an older version of the app. */
  const advice = raw as Partial<AdviceState> | null | undefined;
  if (!advice || typeof advice !== 'object' || !advice.base || !Array.isArray(advice.base.decklist)) return null;
  const names = (list: unknown): string[] =>
    Array.isArray(list) ? list.filter((name): name is string => typeof name === 'string') : [];
  return {
    ...(advice as AdviceState),
    scryfallAdds: Array.isArray(advice.scryfallAdds) ? advice.scryfallAdds : [],
    aiAdds: Array.isArray(advice.aiAdds) ? advice.aiAdds : [],
    pickedAdds: Array.isArray(advice.pickedAdds) ? advice.pickedAdds : [],
    shown: names(advice.shown),
    pickedCuts: names(advice.pickedCuts),
    pickedManaCuts: names(advice.pickedManaCuts),
    pickedManaAdds: names(advice.pickedManaAdds),
  };
}

export function loadSavedState(): SavedState {
  /** The saved state, or an empty one if none was saved or it can't be read. */
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return EMPTY_STATE;
    const parsed = JSON.parse(raw) as Partial<SavedState>;
    if (!parsed || typeof parsed !== 'object') return EMPTY_STATE;
    const deck = parsed.deck && Array.isArray(parsed.deck.decklist) ? parsed.deck : null;
    return {
      workflow: parsed.workflow === 'existing' || parsed.workflow === 'inspiration' ? parsed.workflow : 'build',
      buildForm: parsed.buildForm ?? null,
      existingForm: parsed.existingForm ?? null,
      inspiration:
        parsed.inspiration && typeof parsed.inspiration.prompt === 'string'
          ? { ...parsed.inspiration, suggestions: Array.isArray(parsed.inspiration.suggestions) ? parsed.inspiration.suggestions : [] }
          : null,
      session: deck ? parsed.session ?? null : null,
      deck,
      previousLibrary: deck && Array.isArray(parsed.previousLibrary) ? parsed.previousLibrary : null,
      changeRequest: typeof parsed.changeRequest === 'string' ? parsed.changeRequest : '',
      revampBudget: typeof parsed.revampBudget === 'string' ? parsed.revampBudget : '',
      selectedCuts:
        deck && Array.isArray(parsed.selectedCuts)
          ? parsed.selectedCuts.filter((name): name is string => typeof name === 'string')
          : [],
      advice: validAdvice(parsed.advice),
    };
  } catch {
    return EMPTY_STATE;
  }
}

export function saveState(state: SavedState): void {
  /** Save the state (best effort: storage may be full or blocked in private mode). */
  try {
    const session = state.session
      ? ({ ...state.session, values: withoutToken(state.session.values) } as SavedSession)
      : null;
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        ...state,
        buildForm: withoutToken(state.buildForm),
        existingForm: withoutToken(state.existingForm),
        session,
      }),
    );
  } catch {
    // Not saved - the app still works, it just won't survive a refresh.
  }
}

export function clearSavedState(): void {
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch {
    // ignore
  }
}
