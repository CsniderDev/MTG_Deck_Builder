import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import App from '../src/App';
import { STORAGE_KEY, loadSavedState, saveState } from '../src/persist';

function jsonResponse(body) {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const DECK = {
  version: 3,
  commander: { name: "Caesar, Legion's Emperor", count: 1, category: 'Commander' },
  bracket: 4,
  bracket_description: 'High-Power.',
  prompt: 'drain the table',
  decklist: [{ name: 'Impact Tremors', count: 1, category: 'Enchantment' }],
  explanation: 'Plan.',
  notes: [],
  substitutions: [],
  source: 'llm',
};

function routes(extra = {}) {
  return vi.fn((input, init) => {
    const url = typeof input === 'string' ? input : input?.url ?? '';
    if (url === '/api/health') return Promise.resolve(jsonResponse({ status: 'ok', llm_enabled: true, llm_provider: 'Gemini' }));
    if (extra[url]) return extra[url](init);
    return Promise.resolve(jsonResponse({}));
  });
}

describe('saved state', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('restores the deck, its revision and the typed forms after a refresh', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routes({ '/api/decks/build': () => Promise.resolve(jsonResponse(DECK)) }),
    );
    const user = userEvent.setup();
    const first = render(<App />);
    await screen.findByText(/with gemini guidance/i);
    await user.type(screen.getByLabelText(/commander/i), "Caesar, Legion's Emperor");
    await user.type(screen.getByLabelText(/deck concept/i), 'drain the table');
    await user.click(screen.getByRole('button', { name: /build deck/i }));
    await screen.findByText(/v3/);
    await user.type(screen.getByPlaceholderText(/swap out the infinite combos/i), 'more extra combats');
    first.unmount(); // the "refresh"

    render(<App />);
    expect(screen.getByText(/v3/)).toBeInTheDocument();
    expect(screen.getByText(/Impact Tremors/)).toBeInTheDocument();
    expect(screen.getByLabelText(/deck concept/i)).toHaveValue('drain the table');
    expect(screen.getByPlaceholderText(/swap out the infinite combos/i)).toHaveValue('more extra combats');
  });

  it('keeps an unsubmitted pasted decklist and the active tab', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(routes());
    const user = userEvent.setup();
    const first = render(<App />);
    await user.click(screen.getByRole('tab', { name: /start from existing decklist/i }));
    await user.click(screen.getByLabelText(/existing decklist/i));
    await user.paste('1 Sol Ring\n1 Vandalblast');
    first.unmount();

    render(<App />);
    expect(screen.getByRole('tab', { name: /start from existing decklist/i })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByLabelText(/existing decklist/i)).toHaveValue('1 Sol Ring\n1 Vandalblast');
  });

  it('cancels the build in flight when the page is closed, without an error', async () => {
    let seenSignal;
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      routes({
        '/api/decks/build': (init) => new Promise((_resolve, reject) => {
          seenSignal = init.signal;
          init.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
        }),
      }),
    );
    const user = userEvent.setup();
    render(<App />);
    await screen.findByText(/with gemini guidance/i);
    await user.type(screen.getByLabelText(/commander/i), 'Krenko, Mob Boss');
    await user.click(screen.getByRole('button', { name: /build deck/i }));
    await waitFor(() => expect(seenSignal).toBeDefined());

    await act(async () => {
      window.dispatchEvent(new Event('pagehide'));
    });
    expect(seenSignal.aborted).toBe(true);
    expect(document.querySelector('.error')).toBeNull();
  });

  it('never stores a human-verification token and survives unreadable storage', () => {
    saveState({
      workflow: 'build',
      buildForm: { commander: 'Krenko', bracket: 2, prompt: '', turnstile_token: 'secret-token' },
      existingForm: null,
      session: null,
      deck: null,
      previousLibrary: null,
      changeRequest: '',
    });
    expect(localStorage.getItem(STORAGE_KEY)).not.toContain('secret-token');
    expect(loadSavedState().buildForm.commander).toBe('Krenko');

    localStorage.setItem(STORAGE_KEY, '{not json');
    expect(loadSavedState().deck).toBeNull();
  });
});
