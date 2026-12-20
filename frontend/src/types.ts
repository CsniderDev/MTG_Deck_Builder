/**
 * Shared TypeScript types mirroring the Pydantic models in
 * ``backend/app/models/schemas.py``. Keep these in sync when the API contract
 * changes.
 */

export type BracketLevel = 1 | 2 | 3 | 4 | 5;

export type DeckSource = 'llm' | 'heuristic';

export type DeckFormMode = 'build' | 'existing' | 'inspiration';

export interface DeckResponse {
  version: number;
  commander: MagicCard;
  secondary_commander?: MagicCard;
  bracket: BracketLevel;
  bracket_description: string;
  prompt: string;
  decklist: MagicCard[];
  explanation: string;
  notes: string[];
  substitutions: DeckSubstitution[];
  source: DeckSource;
  /** The deck's core game plan, sent back with revisions so they stay on theme. */
  plan?: DeckPlan | null;
  /** How to play the final deck: overview, early/mid/late game and the opening hand. */
  guide?: DeckGuide | null;
  /** True for a revision: ``explanation`` then describes the changes, ``guide.overview`` the deck. */
  revision?: boolean;
}

export interface WinCondition {
  card: string;
  /** Why it wins in this deck; empty when the model's reason was missing or vague. */
  how: string;
  /** The card's own winning rules text, shown when there's no usable reason. */
  quote: string;
  /** What the deck supplies it, e.g. "14 Sagas". */
  fuel: string;
}

export interface DeckGuide {
  overview: string;
  early_game: string;
  mid_game: string;
  late_game: string;
  opening_hand: string;
  win_conditions?: WinCondition[];
  source: DeckSource;
}

export interface DeckPlan {
  strategy: string;
  theme_queries: string[];
  /** Hard cap on the 99's total price in USD, when the user set one. */
  budget?: number | null;
  avoid_queries?: string[];
  /** Cards restored by reverting a swap; later revisions keep them. */
  kept_cards?: string[];
  /** Cards removed by a revision or by reverting the swap that added them; later revisions don't re-add them. */
  cut_cards?: string[];
  /** The deck concept as changed by later revisions (new subtheme or game plan). */
  concept?: string;
  /** EDHREC theme slugs matching the concept (e.g. "energy"); they seed candidate pools. */
  edhrec_themes?: string[];
  /** Real cards web research found for the concept, offered again in revisions. */
  research_cards?: string[];
}

export interface DeckSubstitution {
  removed: MagicCard[];
  added: MagicCard[];
  explanation: string;
}

/** What the deck form collects; App adds the live rules lists before sending. */
export interface DeckFormValues {
  commander: string;
  secondary_commander?: string;
  bracket: BracketLevel;
  prompt: string;
  /**
   * The budget box (USD). For a build it covers the whole deck, commanders included;
   * for an imported deck's revision it caps what the added cards cost. Empty means the
   * budget written in the prompt (if any) applies.
   */
  budget?: number;
  turnstile_token?: string;
}

/** Form values for the "start from existing decklist" workflow. */
export interface ExistingDeckFormValues extends DeckFormValues {
  decklist_text: string;
}

export interface BuildDeckPayload extends DeckFormValues {
  gamechangers: string[];
  banned_list: string[];
}

export interface RevampDeckPayload extends Omit<BuildDeckPayload, 'budget'> {
  /** What this revision's added cards may cost in total (USD); cuts free up nothing. */
  upgrade_budget?: number;
  previous_version: number;
  previous_decklist: MagicCard[];
  change_request: string;
  /** Cards picked to cut in the deck view; the server cuts them like "cut X". */
  selected_cuts?: string[];
  plan?: DeckPlan | null;
}

/** A deck idea without a commander: the server suggests five commanders for it. */
export interface SuggestCommandersPayload {
  prompt: string;
  bracket: BracketLevel;
  /** The whole deck's budget; commanders costing a large share of it are skipped. */
  budget?: number;
  /** Commanders already shown ("show different ones"). */
  exclude?: string[];
  banned_list?: string[];
  turnstile_token?: string;
}

export interface CommanderSuggestion {
  card: MagicCard;
  /** Why this commander fits the idea. */
  reason: string;
}

export interface SuggestCommandersResponse {
  suggestions: CommanderSuggestion[];
}

/** The inspiration tab's state, saved across a refresh. */
export interface InspirationDraft {
  prompt: string;
  bracket: BracketLevel;
  budget: string;
  suggestions: CommanderSuggestion[];
  /** The picked commander's name. */
  selected: string | null;
}

export interface HealthStatus {
  status: string;
  llm_enabled: boolean;
  /** Human-friendly name of the active LLM ("Gemini", "ChatGPT"), or null when disabled. */
  llm_provider?: string | null;
  /** True when the server requires an access code for build/revamp requests. */
  access_code_required?: boolean;
}

export interface CommanderCompanionOptionsResponse {
  primary_name: string;
  relationship?: string | null;
  secondary_kind?: 'commander' | 'background' | null;
  options: string[];
}

export interface BannedListResponse {
  banned_list: string[];
}

export interface GamechangersResponse {
  gamechangers: string[];
}

export interface AutocompleteResponse {
  suggestions: string[];
}

// types/mtg.ts

export interface ScryfallImageUris {
  small?: string;
  normal?: string;
  large?: string;
  png?: string;
  art_crop?: string;
  border_crop?: string;
}

export interface ScryfallCardFace {
  name: string;
  image_uris?: ScryfallImageUris;
  type_line?: string;
  oracle_text?: string;
}

export interface MagicCard {
  name: string;
  count: number;
  category?: string;
  scryfall_id?: string;
  type_line?: string;
  oracle_text?: string;
  price?: string;
  mana_cost?: string;
  produced_mana?: string[];
  colors?: string[];
  color_identity?: string[];
  image_uris?: ScryfallImageUris;
  card_faces?: ScryfallCardFace[];
}