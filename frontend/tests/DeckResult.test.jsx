import { describe, it, expect, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import DeckResult, { CUT_ONLY_REQUEST, buildDeckText } from '../src/components/DeckResult';

function makeDeck(overrides = {}) {
  return {
    version: 1,
    commander: { name: 'Atraxa, Praetors\' Voice', count: 1, category: 'Commander' },
    bracket: 3,
    bracket_description: 'Upgraded: above-precon.',
    prompt: 'proliferate',
    decklist: [
      { name: 'Sol Ring', count: 1, category: 'Ramp' },
      { name: 'Arcane Signet', count: 1, category: 'Ramp' },
      { name: 'Swords to Plowshares', count: 1, category: 'Removal' },
      { name: 'Forest', count: 8, category: 'Land' },
    ],
    explanation: 'First paragraph.\n\nSecond paragraph.',
    notes: ['Padded 90 basic lands to reach 99.'],
    substitutions: [],
    source: 'heuristic',
    ...overrides,
  };
}

describe('DeckResult', () => {
  it('renders commander, version badge, bracket, source and total count', () => {
    render(<DeckResult deck={makeDeck()} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByRole('heading', { name: /Atraxa, Praetors' Voice/ })).toBeInTheDocument();
    expect(screen.getByText(/v1/)).toBeInTheDocument();
    expect(screen.getByText(/Bracket 3/)).toBeInTheDocument();
    expect(screen.getByText(/source: heuristic/)).toBeInTheDocument();
    // 1 + 1 + 1 + 8 (decklist) + 1 commander = 12
    expect(screen.getByText(/12 cards total/)).toBeInTheDocument();
  });

  it('groups cards by type, in type order, with counts', () => {
    const deck = makeDeck({
      decklist: [
        { name: 'Sol Ring', count: 1, category: 'Ramp', type_line: 'Artifact' },
        { name: 'Swords to Plowshares', count: 1, category: 'Removal', type_line: 'Instant' },
        { name: 'Solemn Simulacrum', count: 1, category: 'Ramp', type_line: 'Artifact Creature — Golem' },
        { name: 'Dryad Arbor', count: 1, category: 'Land', type_line: 'Land Creature — Forest Dryad' },
        { name: 'Forest', count: 8, category: 'Land', type_line: 'Basic Land — Forest' },
        { name: 'Bala Ged Recovery // Bala Ged Sanctuary', count: 1, category: 'Utility', type_line: 'Sorcery // Land' },
      ],
    });
    render(<DeckResult deck={deck} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    const headings = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent);
    const groups = headings.filter((h) => /\(\d+\)$/.test(h));
    expect(groups).toEqual(['Creatures (1)', 'Instants (1)', 'Sorceries (1)', 'Artifacts (1)', 'Lands (9)']);
  });

  it('falls back to the backend category when a card has no type line', () => {
    render(<DeckResult deck={makeDeck()} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByRole('heading', { name: /^Ramp \(2\)$/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /^Removal \(1\)$/i })).toBeInTheDocument();
    // A "Land" category joins the Lands group.
    expect(screen.getByRole('heading', { name: /^Lands \(8\)$/i })).toBeInTheDocument();
    expect(screen.getByText(/Sol Ring/)).toBeInTheDocument();
    expect(screen.getByText(/Arcane Signet/)).toBeInTheDocument();
  });

  it('renders each note', () => {
    render(<DeckResult deck={makeDeck()} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByText(/Padded 90 basic lands/)).toBeInTheDocument();
    // Collapsed, and after the deck list and revamp panel.
    const notes = screen.getByText('Build notes (1)').closest('details');
    expect(notes).not.toHaveAttribute('open');
    const revamp = screen.getByRole('heading', { name: 'Revamp this deck' });
    expect(revamp.compareDocumentPosition(notes) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('renders multi-paragraph explanation', () => {
    render(<DeckResult deck={makeDeck()} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByText('First paragraph.')).toBeInTheDocument();
    expect(screen.getByText('Second paragraph.')).toBeInTheDocument();
  });

  it('copies a formatted decklist to clipboard and flashes "Copied!"', async () => {
    // userEvent.setup() installs its own clipboard, so spy after it.
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    render(<DeckResult deck={makeDeck()} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    const copy = screen.getByRole('button', { name: 'Copy decklist (12 cards)' });
    // In the revamp panel, which stays beside the list while scrolling - not up in the header.
    expect(copy.closest('aside')).toContainElement(screen.getByRole('heading', { name: 'Revamp this deck' }));
    expect(copy.closest('header')).toBeNull();
    await user.click(copy);

    expect(writeText).toHaveBeenCalledTimes(1);
    const text = writeText.mock.calls[0][0];
    // The commander sits under a // COMMANDER header (as ManaBox exports it), then a blank line, then the 99.
    expect(text.startsWith("// COMMANDER\n1 Atraxa, Praetors' Voice\n\n")).toBe(true);
    expect(text).toContain('1 Sol Ring');
    expect(text).toContain('8 Forest');
    expect(text.match(/Atraxa/g)).toHaveLength(1);
    expect(await screen.findByRole('button', { name: /copied/i })).toBeInTheDocument();
  });

  it('exports both partner commanders under the // COMMANDER header', () => {
    const deck = makeDeck({ secondary_commander: { name: 'Thrasios, Triton Hero', count: 1 } });
    const text = buildDeckText(deck);
    expect(text.startsWith("// COMMANDER\n1 Atraxa, Praetors' Voice\n1 Thrasios, Triton Hero\n\n8 Forest\n")).toBe(true);
  });

  it('submits the change request through onRevamp and clears the textarea on success', async () => {
    const onRevamp = vi.fn().mockResolvedValue(true);
    const user = userEvent.setup();
    render(<DeckResult deck={makeDeck()} onRevamp={onRevamp} onRevertSubstitution={() => {}} revamping={false} />);

    const textarea = screen.getByPlaceholderText(/swap out the infinite combos/i);
    await user.type(textarea, 'add two board wipes');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    expect(onRevamp).toHaveBeenCalledWith('add two board wipes');
    expect(textarea).toHaveValue('');
  });

  it('passes the upgrade budget with the change request', async () => {
    const onRevamp = vi.fn().mockResolvedValue(true);
    const user = userEvent.setup();
    render(<DeckResult deck={makeDeck()} onRevamp={onRevamp} onRevertSubstitution={() => {}} revamping={false} />);

    await user.type(screen.getByLabelText(/upgrade budget/i), '200');
    await user.type(screen.getByPlaceholderText(/swap out the infinite combos/i), 'upgrade this precon');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    expect(onRevamp).toHaveBeenCalledWith('upgrade this precon', undefined, 200);
    expect(screen.getByLabelText(/upgrade budget/i)).toHaveValue('');
  });

  it("says a blank upgrade budget keeps the deck's own cap", () => {
    const deck = makeDeck({ plan: { strategy: 'Go wide.', theme_queries: [], budget: 150 } });
    render(<DeckResult deck={deck} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByLabelText(/upgrade budget/i)).toHaveAttribute('placeholder', "Blank: keep the deck's $150.00 cap");
  });

  it('keeps the change request in the field when onRevamp fails', async () => {
    const onRevamp = vi.fn().mockResolvedValue(false);
    const user = userEvent.setup();
    render(<DeckResult deck={makeDeck()} onRevamp={onRevamp} onRevertSubstitution={() => {}} revamping={false} />);

    const textarea = screen.getByPlaceholderText(/swap out the infinite combos/i);
    await user.type(textarea, 'keep this prompt');
    await user.click(screen.getByRole('button', { name: /generate v2/i }));

    expect(onRevamp).toHaveBeenCalledWith('keep this prompt');
    expect(textarea).toHaveValue('keep this prompt');
  });

  it('disables revamp button while revamping', () => {
    render(<DeckResult deck={makeDeck({ version: 2 })} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={true} />);
    const button = screen.getByRole('button', { name: /revamping/i });
    expect(button).toBeDisabled();
  });

  it('shows version badge for higher iterations', () => {
    render(<DeckResult deck={makeDeck({ version: 4 })} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByText(/v4/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /generate v5/i })).toBeInTheDocument();
  });

  it('does not call onRevamp when change request is empty', async () => {
    const onRevamp = vi.fn();
    const user = userEvent.setup();
    render(<DeckResult deck={makeDeck()} onRevamp={onRevamp} onRevertSubstitution={() => {}} revamping={false} />);
    const button = screen.getByRole('button', { name: /generate v2/i });
    expect(button).toBeDisabled();
    await user.click(button);
    expect(onRevamp).not.toHaveBeenCalled();
  });

  it('renders substitution revert controls and forwards clicks', async () => {
    const onRevertSubstitution = vi.fn();
    const user = userEvent.setup();
    render(
      <DeckResult
        deck={makeDeck({
          substitutions: [
            {
              removed: [{ name: 'Cultivate', count: 1, category: 'Ramp' }],
              added: [{ name: "Nature's Lore", count: 1, category: 'Ramp' }],
              explanation: 'Lower the curve.',
            },
          ],
        })}
        onRevamp={() => Promise.resolve(true)}
        onRevertSubstitution={onRevertSubstitution}
        revamping={false}
      />,
    );

    await user.click(screen.getByRole('button', { name: /revert this swap/i }));
    expect(onRevertSubstitution).toHaveBeenCalledTimes(1);
    expect(onRevertSubstitution.mock.calls[0][0].removed[0].name).toBe('Cultivate');
  });

  const guide = {
    overview: 'Whole-deck overview.',
    early_game: 'Ramp early.',
    mid_game: 'Build the engine.',
    late_game: 'Close it out.',
    opening_hand: 'Keep three lands and a ramp piece.',
    source: 'llm',
  };

  it('shows the play guide for a build, using the explanation as the overview', () => {
    const deck = makeDeck({ explanation: 'Build overview.\n\nHow this deck wins: drains.', guide });
    render(<DeckResult deck={deck} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByRole('heading', { name: 'About this deck' })).toBeInTheDocument();
    expect(screen.getByText('Build overview.')).toBeInTheDocument();
    expect(screen.getByText('Ramp early.')).toBeInTheDocument();
    expect(screen.getByText('Turn 7+')).toBeInTheDocument();
    expect(screen.getByText('Keep three lands and a ramp piece.')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Explanation' })).not.toBeInTheDocument();
  });

  it('lays out the win conditions as cards', () => {
    const wins = [
      { card: 'Exsanguinate', how: '', quote: 'Each opponent loses X life.', fuel: '' },
      { card: 'Narci, Fable Singer', how: 'Each finished Saga drains every opponent.', quote: '', fuel: '14 Sagas' },
    ];
    render(
      <DeckResult
        deck={makeDeck({ explanation: 'Build overview.', guide: { ...guide, win_conditions: wins } })}
        onRevamp={() => {}}
        onRevertSubstitution={() => {}}
        revamping={false}
      />,
    );
    const list = screen.getByRole('list', { name: 'Win conditions' });
    const items = [...list.querySelectorAll(':scope > li')];
    expect(within(items[0]).getByRole('heading', { name: 'Exsanguinate' })).toBeInTheDocument();
    expect(within(items[0]).getByText('Each opponent loses X life.')).toBeInTheDocument();
    expect(within(items[1]).getByRole('list', { name: 'What powers Narci, Fable Singer' })).toHaveTextContent('14 Sagas');
  });

  it('highlights deck cards named in the guide and shows the card on hover', async () => {
    const user = userEvent.setup();
    const deck = makeDeck({
      decklist: [
        { name: 'Sol Ring', count: 1, category: 'Ramp', image_uris: { normal: 'sol.jpg', large: 'sol-large.jpg' } },
        { name: 'Arcane Signet', count: 1, category: 'Ramp' },
      ],
      explanation: 'Atraxa leads; cast Sol Ring or arcane signet early. Solitude is not in the deck.',
      guide,
    });
    const { container } = render(
      <DeckResult deck={deck} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />,
    );
    const overview = container.querySelector('.deck-guide__overview');
    const mentions = [...overview.querySelectorAll('.card-mention')].map((el) => el.textContent);
    // The commander by its short name, any capitalisation; never part of a longer word.
    expect(mentions).toEqual(['Atraxa', 'Sol Ring', 'arcane signet']);

    await user.hover(within(overview).getByText('Sol Ring'));
    expect(document.querySelector('.card-hover-preview img')).toHaveAttribute('alt', 'Sol Ring');
  });

  it("highlights other cards in a win condition's reason, not its own name", () => {
    const wins = [{ card: 'Sol Ring', how: 'Sol Ring pays for Arcane Signet.', quote: '', fuel: '' }];
    render(
      <DeckResult
        deck={makeDeck({ guide: { ...guide, win_conditions: wins } })}
        onRevamp={() => {}}
        onRevertSubstitution={() => {}}
        revamping={false}
      />,
    );
    const item = screen.getByRole('list', { name: 'Win conditions' }).querySelector(':scope > li');
    expect([...item.querySelectorAll('.card-mention')].map((el) => el.textContent)).toEqual(['Arcane Signet']);
  });

  it('shows six win conditions until "Show all" is clicked', async () => {
    const user = userEvent.setup();
    const wins = Array.from({ length: 8 }, (_, i) => ({ card: `Finisher ${i}`, how: 'Drains.', quote: '', fuel: '' }));
    render(
      <DeckResult
        deck={makeDeck({ guide: { ...guide, win_conditions: wins } })}
        onRevamp={() => {}}
        onRevertSubstitution={() => {}}
        revamping={false}
      />,
    );
    const list = screen.getByRole('list', { name: 'Win conditions' });
    expect(list.querySelectorAll(':scope > li')).toHaveLength(6);
    await user.click(screen.getByRole('button', { name: 'Show all 8 win conditions' }));
    expect(list.querySelectorAll(':scope > li')).toHaveLength(8);
  });

  it('turns the plain-text win list of an older saved deck into cards', () => {
    const explanation =
      'Build overview.\n\nHow this deck wins:\n' +
      'Exsanguinate: its rules text: "Each opponent loses X life."\n' +
      'Narci, Fable Singer: Each finished Saga drains every opponent. This deck has 14 Sagas to power it.';
    render(
      <DeckResult deck={makeDeck({ explanation, guide })} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />,
    );
    expect(screen.getByText('Build overview.')).toBeInTheDocument();
    expect(screen.queryByText(/How this deck wins:/)).not.toBeInTheDocument();
    const items = [...screen.getByRole('list', { name: 'Win conditions' }).querySelectorAll(':scope > li')];
    expect(items).toHaveLength(2);
    expect(within(items[0]).getByText('Each opponent loses X life.')).toBeInTheDocument();
    expect(within(items[1]).getByText('Each finished Saga drains every opponent.')).toBeInTheDocument();
    expect(within(items[1]).getByText('14 Sagas')).toBeInTheDocument();
  });

  it('shows what changed and the whole-deck overview after a revision', () => {
    const deck = makeDeck({ version: 2, revision: true, explanation: 'Swapped in more removal.', guide });
    render(<DeckResult deck={deck} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    expect(screen.getByRole('heading', { name: 'What changed in v2' })).toBeInTheDocument();
    expect(screen.getByText('Swapped in more removal.')).toBeInTheDocument();
    expect(screen.getByText('Whole-deck overview.')).toBeInTheDocument();
  });
  it('marks cards to cut in the list and sends them with the revision', async () => {
    const onRevamp = vi.fn().mockResolvedValue(true);
    const onSelectedCutsDraft = vi.fn();
    const user = userEvent.setup();
    render(
      <DeckResult
        deck={makeDeck()}
        onRevamp={onRevamp}
        onRevertSubstitution={() => {}}
        revamping={false}
        onSelectedCutsDraft={onSelectedCutsDraft}
      />,
    );
    // Basics have no cut button.
    expect(screen.queryByRole('button', { name: 'Cut Forest' })).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Cut Sol Ring' }));
    await user.click(screen.getByRole('button', { name: 'Cut Arcane Signet' }));
    expect(screen.getByRole('button', { name: 'Keep Sol Ring', pressed: true })).toBeInTheDocument();
    const picks = screen.getByRole('list', { name: 'Cards to cut' });
    expect(within(picks).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'Sol Ring\u00d7',
      'Arcane Signet\u00d7',
    ]);
    expect(onSelectedCutsDraft).toHaveBeenLastCalledWith(['Sol Ring', 'Arcane Signet']);

    // Un-pick one from the revamp panel, then submit with an empty request box.
    await user.click(within(picks).getByRole('button', { name: 'Keep Arcane Signet' }));
    await user.click(screen.getByRole('button', { name: /generate v2/i }));
    expect(onRevamp).toHaveBeenCalledWith(CUT_ONLY_REQUEST, undefined, undefined, ['Sol Ring']);
    expect(screen.queryByRole('list', { name: 'Cards to cut' })).not.toBeInTheDocument();
  });

  it('restores picked cuts and drops ones no longer in the deck', () => {
    render(
      <DeckResult
        deck={makeDeck()}
        onRevamp={() => {}}
        onRevertSubstitution={() => {}}
        revamping={false}
        initialSelectedCuts={['Sol Ring', 'Gone Card']}
      />,
    );
    const picks = screen.getByRole('list', { name: 'Cards to cut' });
    expect(within(picks).getAllByRole('listitem')).toHaveLength(1);
    expect(screen.getByText('Cutting 1 card')).toBeInTheDocument();
  });

  it('shows section links for small screens', () => {
    render(<DeckResult deck={makeDeck()} onRevamp={() => {}} onRevertSubstitution={() => {}} revamping={false} />);
    const nav = screen.getByRole('navigation', { name: 'Jump to a section' });
    expect(within(nav).getAllByRole('link').map((a) => a.getAttribute('href'))).toEqual([
      '#deck-cards',
      '#deck-revamp',
      '#deck-stats',
    ]);
  });
});
