import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import App from '../src/App';

function jsonResponse(body, init = {}) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
    ...init,
  });
}

function makeDeckPayload(version = 1, commanderName = 'Atraxa, Praetors\' Voice') {
  return {
    version,
    commander: { name: commanderName, count: 1, category: 'Commander' },
    bracket: 3,
    bracket_description: 'Upgraded.',
    prompt: 'proliferate',
    decklist: [{ name: 'Sol Ring', count: 1, category: 'Ramp' }],
    explanation: 'Plan.',
    notes: [],
    substitutions: [],
    source: 'llm',
  };
}

const QUERY = {
  query: 'o:"+1/+1 counter"',
  full_query: '(o:"+1/+1 counter") -t:basic id<=wubg f:commander',
  description: 'Cards that add +1/+1 counters',
  offset: 0,
  total: 30,
  next_offset: 10,
  status: 'ok',
  message: '',
};

function advice(name, source, extra = {}) {
  return { card: { name, count: 1, price: '1.00', type_line: 'Enchantment' }, reason: `${name} helps.`, source, played: '', game_changer: false, ...extra };
}

function makeAdvicePayload(overrides = {}) {
  return {
    mode: 'full',
    commander: { name: "Atraxa, Praetors' Voice", count: 1, category: 'Commander', color_identity: ['W', 'U', 'B', 'G'] },
    bracket: 2,
    decklist: [
      { name: 'Sol Ring', count: 1, type_line: 'Artifact', price: '1.00' },
      { name: 'Pongify', count: 1, type_line: 'Instant', price: '0.50' },
    ],
    summary: 'A counters deck.',
    query: QUERY,
    scryfall_adds: [advice('Doubling Season', 'scryfall')],
    ai_adds: [advice('Branching Evolution', 'ai')],
    cuts: [advice('Pongify', 'ai', { card: { name: 'Pongify', count: 1, type_line: 'Instant' } })],
    mana_cuts: [],
    mana_adds: [],
    notes: [],
    deck_gamechangers: [],
    gamechanger_limit: 0,
    ...overrides,
  };
}

function adviseBodies(fetchSpy) {
  return fetchSpy.mock.calls.filter((call) => call[0] === '/api/decks/advise').map((call) => JSON.parse(call[1].body));
}

function urlOf(input) {
  return typeof input === 'string' ? input : input?.url ?? '';
}

function routedFetch(routes) {
  return vi.fn((input) => {
    const url = urlOf(input);
    for (const [pattern, response] of routes) {
      if (typeof pattern === 'string' ? url === pattern : pattern.test(url)) {
        return Promise.resolve(typeof response === 'function' ? response() : response);
      }
    }
    return Promise.resolve(jsonResponse({}));
  });
}

describe('App', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('shows a warning when LLM is disabled', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: false })],
      ]),
    );
    render(<App />);
    expect(await screen.findByText(/no llm api key configured/i)).toBeInTheDocument();
  });

  it('hides the LLM warning when an LLM is configured', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
      ]),
    );
    render(<App />);
    await waitFor(() => {
      expect(screen.queryByText(/no llm api key configured/i)).not.toBeInTheDocument();
    });
    expect(screen.getByText(/with gemini guidance/i)).toBeInTheDocument();
  });

  it('builds a deck and then revamps it, incrementing the version', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/build', () => jsonResponse(makeDeckPayload(1))],
        ['/api/decks/revamp', () => jsonResponse(makeDeckPayload(2, 'Atraxa, Praetors\' Voice'))],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(screen.getByLabelText(/deck concept/i), 'proliferate');
    await user.click(screen.getByRole('button', { name: /build deck/i }));

    expect(await screen.findByText(/v1/)).toBeInTheDocument();
    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/decks/build',
      expect.objectContaining({ method: 'POST' }),
    );

    await user.type(screen.getByPlaceholderText(/swap out the infinite combos/i), 'fewer combos');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    expect(await screen.findByText(/v2/)).toBeInTheDocument();
    expect(fetchSpy).toHaveBeenLastCalledWith(
      '/api/decks/revamp',
      expect.objectContaining({ method: 'POST' }),
    );
    const revampBody = JSON.parse(fetchSpy.mock.lastCall[1].body);
    expect(revampBody.commander).toBe('Atraxa');
    expect(revampBody.previous_version).toBe(1);
    expect(revampBody.change_request).toBe('fewer combos');
    expect(revampBody.previous_decklist).toEqual([{ name: 'Sol Ring', count: 1, category: 'Ramp' }]);
  });

  it('renders LLM substitution explanations after a revamp', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/build', () => jsonResponse(makeDeckPayload(1))],
        [
          '/api/decks/revamp',
          () =>
            jsonResponse({
              ...makeDeckPayload(2),
              substitutions: [
                {
                  removed: [{ name: 'Cultivate', count: 1 }],
                  added: [{ name: 'Nature\'s Lore', count: 1 }],
                  explanation: 'Nature\'s Lore ramps earlier and keeps the mana curve lower.',
                },
              ],
            }),
        ],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(screen.getByLabelText(/deck concept/i), 'proliferate');
    await user.click(screen.getByRole('button', { name: /build deck/i }));
    await screen.findByText(/v1/);

    await user.type(screen.getByPlaceholderText(/swap out the infinite combos/i), 'more efficient ramp');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    expect(await screen.findByText(/LLM substitutions/i)).toBeInTheDocument();
    expect(screen.getByText(/Cultivate/)).toBeInTheDocument();
    expect(screen.getByText(/^Nature's Lore$/)).toBeInTheDocument();
    expect(screen.getByText(/ramps earlier and keeps the mana curve lower/i)).toBeInTheDocument();
    expect(fetchSpy).toHaveBeenCalled();
  });

  it('can locally revert an unwanted substitution from the diff panel', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        [
          '/api/decks/build',
          () =>
            jsonResponse({
              ...makeDeckPayload(1),
              decklist: [{ name: 'Cultivate', count: 1, category: 'Ramp' }],
            }),
        ],
        [
          '/api/decks/revamp',
          () =>
            jsonResponse({
              ...makeDeckPayload(2),
              decklist: [{ name: "Nature's Lore", count: 1, category: 'Ramp' }],
              substitutions: [
                {
                  removed: [{ name: 'Cultivate', count: 1, category: 'Ramp' }],
                  added: [{ name: "Nature's Lore", count: 1, category: 'Ramp' }],
                  explanation: 'Nature\'s Lore ramps faster.',
                },
              ],
            }),
        ],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(screen.getByLabelText(/deck concept/i), 'proliferate');
    await user.click(screen.getByRole('button', { name: /build deck/i }));
    await screen.findByText(/v1/);

    await user.type(screen.getByPlaceholderText(/swap out the infinite combos/i), 'better ramp');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    await screen.findByRole('button', { name: /revert this swap/i });
    await user.click(screen.getByRole('button', { name: /revert this swap/i }));

    expect(screen.queryByText(/^Nature's Lore$/)).not.toBeInTheDocument();
    expect(screen.getByText(/Cultivate/)).toBeInTheDocument();
    expect(screen.queryByText(/LLM substitutions/i)).not.toBeInTheDocument();
    expect(screen.getByText(/v2/)).toBeInTheDocument();

    // The next revision tells the server to keep the card the user reverted back in.
    await user.type(screen.getByPlaceholderText(/swap out the infinite combos/i), 'more draw');
    await user.click(screen.getByRole('button', { name: /generate v3/i }));
    const revampBodies = globalThis.fetch.mock.calls
      .filter(([input]) => urlOf(input) === '/api/decks/revamp')
      .map(([, init]) => JSON.parse(init.body));
    expect(revampBodies).toHaveLength(2);
    expect(revampBodies[1].plan.kept_cards).toEqual(['Cultivate']);
    // The card the reverted swap added is remembered as unwanted.
    expect(revampBodies[1].plan.cut_cards).toEqual(["Nature's Lore"]);
    expect(revampBodies[1].previous_decklist.map((card) => card.name)).toContain('Cultivate');
  });

  it('keeps the revamp prompt when the returned deck is unchanged', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/build', () => jsonResponse(makeDeckPayload(1))],
        ['/api/decks/revamp', () => jsonResponse(makeDeckPayload(2))],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);
    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(screen.getByLabelText(/deck concept/i), 'proliferate');
    await user.click(screen.getByRole('button', { name: /build deck/i }));
    await screen.findByText(/v1/);

    const revampInput = screen.getByPlaceholderText(/swap out the infinite combos/i);
    await user.type(revampInput, 'try a different plan');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    expect(await screen.findByText(/v2/)).toBeInTheDocument();
    expect(revampInput).toHaveValue('try a different plan');
  });

  it('surfaces error messages from the API', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        [
          '/api/decks/build',
          () =>
            new Response(JSON.stringify({ detail: "'Foo' is not a valid commander." }), {
              status: 400,
              headers: { 'Content-Type': 'application/json' },
            }),
        ],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.type(screen.getByLabelText(/commander/i), 'Foo');
    await user.click(screen.getByRole('button', { name: /build deck/i }));

    expect(await screen.findByText(/'Foo' is not a valid commander\./)).toBeInTheDocument();
  });

  it('asks for suggestions for an existing decklist instead of changing it', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/advise', () => jsonResponse(makeAdvicePayload())],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.click(screen.getByRole('tab', { name: /start from existing decklist/i }));
    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(screen.getByLabelText(/what do you want from this deck/i), 'more counters');
    await user.type(screen.getByLabelText(/budget for new cards/i), '200');
    await user.type(screen.getByLabelText(/existing decklist/i), '1 Atraxa, Praetors\' Voice{enter}1 Sol Ring');
    await user.click(screen.getByLabelText(/optimize the mana base/i));
    await user.click(screen.getByRole('button', { name: /suggest changes/i }));

    expect(await screen.findByRole('heading', { name: /suggestions for atraxa/i })).toBeInTheDocument();
    expect(fetchSpy.mock.calls.some((call) => call[0] === '/api/decks/revamp')).toBe(false);
    const body = adviseBodies(fetchSpy)[0];
    expect(body.commander).toBe('Atraxa');
    expect(body.mode).toBe('full');
    expect(body.prompt).toBe('more counters');
    expect(body.decklist).toEqual([{ name: 'Sol Ring', count: 1 }]);
    expect(body.budget).toBe(200);
    expect(body.optimize_mana_base).toBe(true);
    // The search is described in words, with its terms and a link to Scryfall.
    expect(screen.getByText(/cards that add \+1\/\+1 counters/i)).toBeInTheDocument();
    expect(screen.getByText('o:"+1/+1 counter"')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /open on scryfall/i })).toHaveAttribute(
      'href',
      expect.stringContaining('scryfall.com/search?q='),
    );
  });

  it('applies picked additions and cuts to the copied decklist and keeps picks across refreshes', async () => {
    let calls = 0;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/advise', () => {
          calls += 1;
          return jsonResponse(calls === 1 ? makeAdvicePayload() : makeAdvicePayload({
            mode: 'more',
            decklist: [],
            cuts: [],
            scryfall_adds: [advice('Hardened Scales', 'scryfall')],
            ai_adds: [advice('Ozolith, the Shattered Spire', 'ai')],
            query: { ...QUERY, offset: 10, next_offset: null },
          }));
        }],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );
    const user = userEvent.setup();
    // userEvent.setup() installs its own clipboard, so spy after it.
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    render(<App />);
    await screen.findByText(/with gemini guidance/i);
    await user.click(screen.getByRole('tab', { name: /start from existing decklist/i }));
    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(screen.getByLabelText(/existing decklist/i), '1 Sol Ring{enter}1 Pongify');
    await user.click(screen.getByRole('button', { name: /suggest changes/i }));
    await screen.findByRole('heading', { name: /suggestions for atraxa/i });

    await user.click(screen.getByRole('button', { name: 'Add Doubling Season' }));
    await user.click(screen.getByRole('button', { name: 'Cut Pongify' }));
    expect(screen.getByText(/1 to add · 1 to cut/)).toBeInTheDocument();

    // A refresh replaces the lists but the picked card stays picked.
    await user.click(screen.getByRole('button', { name: /more suggestions/i }));
    await screen.findByText('Hardened Scales');
    const refresh = adviseBodies(fetchSpy)[1];
    expect(refresh.mode).toBe('more');
    expect(refresh.query).toBe('o:"+1/+1 counter"');
    expect(refresh.query_offset).toBe(10);
    expect(refresh.exclude).toEqual(expect.arrayContaining(['Doubling Season', 'Branching Evolution']));
    expect(screen.getByRole('region', { name: /picked to add/i })).toHaveTextContent('Doubling Season');

    await user.click(screen.getByRole('button', { name: /copy decklist/i }));
    const text = writeText.mock.calls[0][0];
    expect(text).toContain('// COMMANDER\n1 Atraxa, Praetors\' Voice');
    expect(text).toContain('1 Doubling Season');
    expect(text).toContain('1 Sol Ring');
    expect(text).not.toContain('Pongify');
  });

  it('strips trailing set code and collector number noise from pasted decklists', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/advise', () => jsonResponse(makeAdvicePayload())],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.click(screen.getByRole('tab', { name: /start from existing decklist/i }));
    await user.type(screen.getByLabelText(/commander/i), 'Atraxa');
    await user.type(
      screen.getByLabelText(/existing decklist/i),
      '1 Atraxa, Praetors\' Voice [ONE] 001{enter}1 Sol Ring (OTJ) 251{enter}1 Arcane Signet [MKM]148*',
    );
    await user.click(screen.getByRole('button', { name: /suggest changes/i }));

    await screen.findByRole('heading', { name: /suggestions for/i });
    expect(adviseBodies(fetchSpy)[0].decklist).toEqual([
      { name: 'Sol Ring', count: 1 },
      { name: 'Arcane Signet', count: 1 },
    ]);
  });

  it('sends only card names for a ManaBox export with set codes, collector numbers and foil markers', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/decks/advise', () => jsonResponse(makeAdvicePayload())],
        [/\/api\/cards\/autocomplete/, jsonResponse({ suggestions: [] })],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.click(screen.getByRole('tab', { name: /start from existing decklist/i }));
    await user.type(screen.getByLabelText(/commander/i), "Caesar, Legion's Emperor");
    await user.click(screen.getByLabelText(/existing decklist/i));
    await user.paste(
      [
        '//COMMANDER',
        "1 Caesar, Legion's Emperor (PIP) 1 *F*",
        '',
        '1 Vandalblast (PIP) 355',
        '1 Lightning Bolt (PLST) 2X2-117 *F*',
        '1 Fire // Ice (MH2) 290 *E*',
        '12 Mountain (PIP) 323',
      ].join('\n'),
    );
    await user.click(screen.getByRole('button', { name: /suggest changes/i }));

    await screen.findByRole('heading', { name: /suggestions for/i });
    expect(adviseBodies(fetchSpy)[0].decklist).toEqual([
      { name: 'Vandalblast', count: 1 },
      { name: 'Lightning Bolt', count: 1 },
      { name: 'Fire // Ice', count: 1 },
      { name: 'Mountain', count: 12 },
    ]);
  });
  it('finds commanders for an idea, then builds the picked one with the idea as the concept', async () => {
    const suggestion = (name, reason) => ({
      card: { name, count: 1, category: 'Commander', color_identity: ['B', 'R'], price: '2.50' },
      reason,
    });
    const first = ['Krenko, Mob Boss', 'Edgar Markov', 'Teysa Karlov', 'Meren of Clan Nel Toth', 'Elas il-Kor'];
    const second = ['Korvold, Fae-Cursed King', 'Prossh, Skyraider of Kher', 'Chainer, Nightmare Adept', 'Kardur', 'Anje'];
    let suggestCalls = 0;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' })],
        ['/api/commanders/suggest', () => {
          suggestCalls += 1;
          const names = suggestCalls === 1 ? first : second;
          return jsonResponse({ suggestions: names.map((n) => suggestion(n, `${n} drains.`)) });
        }],
        ['/api/decks/build', () => jsonResponse(makeDeckPayload(1, 'Korvold, Fae-Cursed King'))],
      ]),
    );

    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);

    await user.click(screen.getByRole('tab', { name: /start from inspiration/i }));
    expect(screen.queryByLabelText(/^commander$/i)).not.toBeInTheDocument(); // no commander box
    await user.type(screen.getByLabelText(/what should your deck do/i), 'sacrifice creatures to drain the table');
    await user.type(screen.getByLabelText(/^budget$/i), '150');
    await user.click(screen.getByRole('button', { name: /^find commanders$/i }));

    const picks = await screen.findAllByRole('radio');
    expect(picks.map((p) => p.querySelector('.commander-pick__name').textContent)).toEqual(first);
    expect(screen.getByText('Krenko, Mob Boss drains.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /pick a commander to build/i })).toBeDisabled();

    // "Show 5 different" excludes the ones shown.
    await user.click(screen.getByRole('button', { name: /show 5 different commanders/i }));
    await screen.findByText('Korvold, Fae-Cursed King drains.');
    const suggestBodies = fetchSpy.mock.calls
      .filter((call) => call[0] === '/api/commanders/suggest')
      .map((call) => JSON.parse(call[1].body));
    expect(suggestBodies[0]).toMatchObject({ prompt: 'sacrifice creatures to drain the table', bracket: 2, budget: 150 });
    expect(suggestBodies[0]).not.toHaveProperty('exclude');
    expect(suggestBodies[1].exclude).toEqual(first);

    await user.click(screen.getByRole('radio', { name: /Korvold, Fae-Cursed King/ }));
    expect(screen.getByRole('radio', { name: /Korvold, Fae-Cursed King/ })).toHaveAttribute('aria-checked', 'true');
    await user.click(screen.getByRole('button', { name: 'Build deck with Korvold, Fae-Cursed King' }));

    expect(await screen.findByRole('heading', { name: /Korvold, Fae-Cursed King/ })).toBeInTheDocument();
    const buildBody = JSON.parse(fetchSpy.mock.calls.find((call) => call[0] === '/api/decks/build')[1].body);
    expect(buildBody).toMatchObject({
      commander: 'Korvold, Fae-Cursed King',
      prompt: 'sacrifice creatures to drain the table',
      bracket: 2,
      budget: 150,
    });
  });

  it('keeps the idea and suggested commanders across a refresh', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routedFetch([
        ['/api/health', jsonResponse({ status: 'ok', llm_enabled: true })],
        ['/api/commanders/suggest', () => jsonResponse({
          suggestions: [{ card: { name: 'Krenko, Mob Boss', count: 1, category: 'Commander' }, reason: 'Goblins.' }],
        })],
      ]),
    );
    const user = userEvent.setup();
    const { unmount } = render(<App />);
    await user.click(screen.getByRole('tab', { name: /start from inspiration/i }));
    await user.type(screen.getByLabelText(/what should your deck do/i), 'goblins');
    await user.click(screen.getByRole('button', { name: /^find commanders$/i }));
    await user.click(await screen.findByRole('radio', { name: /Krenko/ }));
    unmount();

    render(<App />);
    expect(screen.getByRole('tab', { name: /start from inspiration/i })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByLabelText(/what should your deck do/i)).toHaveValue('goblins');
    expect(screen.getByRole('radio', { name: /Krenko/ })).toHaveAttribute('aria-checked', 'true');
  });
});
