import type {
  AdviseDeckPayload,
  AdviseDeckResponse,
  AutocompleteResponse,
  BannedListResponse,
  BuildDeckPayload,
  CommanderCompanionOptionsResponse,
  DeckResponse,
  GamechangersResponse,
  HealthStatus,
  RevampDeckPayload,
  SuggestCommandersPayload,
  SuggestCommandersResponse,
} from './types';

// Base URL of the FastAPI backend. Empty in local dev (Vite proxies /api to localhost:8000);
// set VITE_API_BASE_URL at build time when the frontend is hosted separately (e.g. GitHub Pages).
const API_BASE = ((import.meta.env.VITE_API_BASE_URL as string | undefined) || '').replace(/\/+$/, '');

function apiUrl(path: string): string {
  /** Prefix an /api path with the configured backend origin. */
  return `${API_BASE}${path}`;
}

const ACCESS_CODE_KEY = 'mtg_access_code';

export function getAccessCode(): string {
  /** Read the saved access code (empty if none, or if storage is unavailable). */
  try {
    return localStorage.getItem(ACCESS_CODE_KEY) || '';
  } catch {
    return '';
  }
}

export function setAccessCode(code: string): void {
  /** Save (or clear, when empty) the access code for future build/revamp requests. */
  try {
    if (code) localStorage.setItem(ACCESS_CODE_KEY, code);
    else localStorage.removeItem(ACCESS_CODE_KEY);
  } catch {
    // Storage blocked (private mode etc.) - the code just won't persist.
  }
}

async function readJson<T>(response: Response, what: string): Promise<T> {
  /** Parse a JSON response, turning an error status into an Error with the server's detail. */
  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as { detail?: string };
    throw new Error(body.detail || `${what} failed with status ${response.status}`);
  }
  return (await response.json()) as T;
}

function getJson<T>(path: string, what: string, signal?: AbortSignal): Promise<T> {
  /** GET a backend path and parse the typed JSON response. */
  return fetch(apiUrl(path), { signal }).then((response) => readJson<T>(response, what));
}

async function postJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  /** Post JSON to the backend (with the saved access code) and parse the typed response. */
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  const accessCode = getAccessCode();
  if (accessCode) headers['X-Access-Code'] = accessCode;
  const response = await fetch(apiUrl(path), {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
    signal,
  });
  return readJson<T>(response, 'Request');
}

export interface RequestOptions {
  /** Aborting it cancels the request; the server then stops the build (and its LLM calls). */
  signal?: AbortSignal;
}

export function buildDeck(payload: BuildDeckPayload, { signal }: RequestOptions = {}): Promise<DeckResponse> {
  /** Request a brand-new deck build from the backend. */
  return postJson<DeckResponse>('/api/decks/build', payload, signal);
}

export function revampDeck(payload: RevampDeckPayload, { signal }: RequestOptions = {}): Promise<DeckResponse> {
  /** Request a revision of an existing decklist from the backend. */
  return postJson<DeckResponse>('/api/decks/revamp', payload, signal);
}

export function suggestCommanders(
  payload: SuggestCommandersPayload,
  { signal }: RequestOptions = {},
): Promise<SuggestCommandersResponse> {
  /** Ask for five commanders that fit a deck idea (the inspiration tab). */
  return postJson<SuggestCommandersResponse>('/api/commanders/suggest', payload, signal);
}

export function adviseDeck(
  payload: AdviseDeckPayload,
  { signal }: RequestOptions = {},
): Promise<AdviseDeckResponse> {
  /** Ask for cards to add and cut for an existing deck (the deck itself is unchanged). */
  return postJson<AdviseDeckResponse>('/api/decks/advise', payload, signal);
}

export function fetchHealth(): Promise<HealthStatus> {
  /** Check whether the backend is reachable and which LLM (if any) is enabled. */
  return getJson<HealthStatus>('/api/health', 'Health check');
}

export async function fetchBannedListAndGamechangers(): Promise<{ banned_list: string[]; gamechangers: string[] }> {
  /** Fetch both live rules lists in parallel; they are sent with every build/revision. */
  const [banned, gamechangers] = await Promise.all([
    getJson<BannedListResponse>('/api/banned', 'Banned list'),
    getJson<GamechangersResponse>('/api/gamechangers', 'Game-changer list'),
  ]);
  return { banned_list: banned.banned_list || [], gamechangers: gamechangers.gamechangers || [] };
}

export interface AutocompleteOptions {
  signal?: AbortSignal;
  commanderOnly?: boolean;
}

export async function autocompleteCommanders(
  query: string,
  { signal, commanderOnly = true }: AutocompleteOptions = {},
): Promise<string[]> {
  /** Fetch commander-name suggestions for the autocomplete input. */
  const params = new URLSearchParams({ q: query, commander_only: String(commanderOnly) });
  const body = await getJson<AutocompleteResponse>(`/api/cards/autocomplete?${params}`, 'Autocomplete', signal);
  return body.suggestions || [];
}

export function fetchCommanderCompanionOptions(
  commander: string,
  { signal }: { signal?: AbortSignal } = {},
): Promise<CommanderCompanionOptionsResponse> {
  /** Fetch valid secondary commander/background options for a selected commander. */
  const params = new URLSearchParams({ q: commander });
  return getJson<CommanderCompanionOptionsResponse>(`/api/cards/commander-options?${params}`, 'Commander options', signal);
}
