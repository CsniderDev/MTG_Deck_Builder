import React, { useEffect } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

// With a site key, the server refuses requests without a fresh token. This stand-in hands
// out a token when "solved" and, like the real widget, clears it when resetKey changes.
vi.mock('../src/components/TurnstileWidget', () => ({
  TURNSTILE_ENABLED: true,
  default: function FakeTurnstile({ onTokenChange, resetKey = 0 }) {
    useEffect(() => {
      if (resetKey) onTokenChange('');
    }, [resetKey]); // eslint-disable-line react-hooks/exhaustive-deps
    return (
      <button type="button" onClick={() => onTokenChange(`token-${resetKey}`)}>
        solve check
      </button>
    );
  },
}));

const { default: InspirationForm } = await import('../src/components/InspirationForm');

const suggestion = (name) => ({ card: { name, count: 1, category: 'Commander', color_identity: ['R'] }, reason: `${name} fits.` });

describe('forms wait for a Turnstile token', () => {
  it('keeps Find and Build disabled until the check passes, and again after a token is spent', async () => {
    const onBuild = vi.fn();
    const onSuggest = vi.fn(async () => [suggestion('Krenko, Mob Boss'), suggestion('Edgar Markov')]);
    const user = userEvent.setup();
    render(
      <InspirationForm
        initial={{ prompt: 'goblins', bracket: 2, budget: '', suggestions: [], selected: null }}
        onSuggest={onSuggest}
        onBuild={onBuild}
      />,
    );

    const find = screen.getByRole('button', { name: /^find commanders$/i });
    expect(find).toBeDisabled();
    await user.click(screen.getByRole('button', { name: /solve check/i }));
    expect(find).toBeEnabled();
    await user.click(find);
    expect(onSuggest.mock.calls[0][0].turnstile_token).toBe('token-0');

    // The token was spent finding commanders: Build waits for the next one.
    await user.click(await screen.findByRole('radio', { name: /Krenko/ }));
    const build = screen.getByRole('button', { name: 'Build deck with Krenko, Mob Boss' });
    expect(build).toBeDisabled();
    expect(screen.getByRole('status')).toHaveTextContent(/checking you're human/i);

    await user.click(screen.getByRole('button', { name: /solve check/i }));
    expect(build).toBeEnabled();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    await user.click(build);
    expect(onBuild).toHaveBeenCalledWith(expect.objectContaining({ commander: 'Krenko, Mob Boss', turnstile_token: 'token-1' }));
  });
});
