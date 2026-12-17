import { describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import MagicCardItem, { PreviewImage } from '../src/components/MagicCard';

const card = {
  name: 'Sol Ring',
  count: 1,
  image_uris: {
    normal: 'https://cards.scryfall.io/normal/sol-ring.jpg',
    large: 'https://cards.scryfall.io/large/sol-ring.jpg',
  },
};

describe('card preview', () => {
  it('shows the list image at once while the large one loads', () => {
    const { container } = render(<MagicCardItem card={card} />);
    fireEvent.mouseEnter(container.querySelector('.card-container'));
    const preview = document.querySelector('.card-hover-preview img');
    expect(preview).not.toBeNull();
    expect(preview.getAttribute('src')).toBe(card.image_uris.normal);
  });

  it('falls back to the list image, then to nothing, instead of a broken image', () => {
    render(<PreviewImage name="Sol Ring" fallbackUrl="normal.jpg" largeUrl="large.jpg" />);
    const img = screen.getByAltText('Sol Ring');
    fireEvent.error(img);
    expect(screen.queryByAltText('Sol Ring')).toBeNull();
  });

  it('uses the large image when there is no list image, and hides it if it fails', () => {
    render(<PreviewImage name="Big" fallbackUrl="" largeUrl="large.jpg" />);
    const img = screen.getByAltText('Big');
    expect(img.getAttribute('src')).toBe('large.jpg');
    fireEvent.error(img);
    expect(screen.queryByAltText('Big')).toBeNull();
  });
});
