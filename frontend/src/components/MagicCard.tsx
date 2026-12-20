import React, { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import type { MagicCard, ScryfallImageUris } from '../types';
interface MagicCardProps {
  card: MagicCard;
  disableHover?: boolean; // Optional prop to disable hover preview if needed
}

/** Resolve a single-faced or front-face image URL for a requested size. */
export function imageUrl(card: MagicCard, size: keyof ScryfallImageUris): string {
  if (card.image_uris) {
    return card.image_uris[size] || '';
  }
  // Fallback to the front face for DFCs
  return card.card_faces?.[0]?.image_uris?.[size] || '';
}

interface PreviewImageProps {
  name: string;
  /** Already shown in the list, so usually cached: displayed immediately. */
  fallbackUrl: string;
  /** Sharper image, swapped in only once it has actually loaded. */
  largeUrl: string;
}

/**
 * The enlarged card. Shows the list's image at once and upgrades to the large one when
 * it loads, so a slow or blocked large image never leaves a broken-image box behind.
 */
export const PreviewImage: React.FC<PreviewImageProps> = ({ name, fallbackUrl, largeUrl }) => {
  const [src, setSrc] = useState<string>(fallbackUrl || largeUrl);
  const [failed, setFailed] = useState<boolean>(false);

  useEffect(() => {
    setSrc(fallbackUrl || largeUrl);
    setFailed(false);
    if (!largeUrl || largeUrl === fallbackUrl || typeof Image === 'undefined') return undefined;
    let active = true;
    const loader = new Image();
    loader.onload = () => {
      if (active) setSrc(largeUrl);
    };
    loader.src = largeUrl;
    return () => {
      active = false;
      loader.onload = null;
    };
  }, [fallbackUrl, largeUrl]);

  if (failed || !src) return null;
  return (
    <img
      src={src}
      alt={name}
      onError={() => {
        // The large image failed: fall back to the list image; if that fails too, show nothing.
        if (src !== fallbackUrl && fallbackUrl) setSrc(fallbackUrl);
        else setFailed(true);
      }}
    />
  );
};

const MagicCardItem: React.FC<MagicCardProps> = ({ card, disableHover }) => {
  /** Render a card image plus an optional centered hover preview. */
  const [isHovered, setIsHovered] = useState<boolean>(false);

  const normalImageUrl = imageUrl(card, 'normal');
  const largeImageUrl = imageUrl(card, 'large');
  const shouldShowPreview =
    isHovered && Boolean(normalImageUrl || largeImageUrl) && !disableHover && typeof document !== 'undefined';

  return (
    <>
      <div
        className="card-container"
        onMouseEnter={() => setIsHovered(true)}
        onMouseLeave={() => setIsHovered(false)}
      >
        {normalImageUrl ? (
          <img
            src={normalImageUrl}
            alt={card.name}
            className="card-image"
            loading="lazy"
          />
        ) : null}
      </div>

      {shouldShowPreview
        ? createPortal(
            <div className="card-hover-preview" aria-hidden="true">
              <PreviewImage name={card.name} fallbackUrl={normalImageUrl} largeUrl={largeImageUrl} />
            </div>,
            document.body,
          )
        : null}
    </>
  );
};

export default MagicCardItem;
