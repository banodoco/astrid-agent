// @vitest-environment jsdom
/**
 * The Pickups view, through the panel the host mounts.
 *
 * A pickup is one line said differently, and an open question until a person
 * decides: these tests hold the view to the order (open ones first, in the order
 * their lines are read, then the ones read and the ones set aside), to the
 * replacement words being edited in place and the words to read following them,
 * and to every decision — recorded, dismissed, reopened — being stored in the
 * document and reversible. The last test renders the view on a script the pack
 * itself would refuse to store, to prove what it says when a pickup's line has
 * gone: the panel is not allowed to lose the words in silence.
 */
import { act, createElement, type ReactElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { TypedContext } from '../../../astrid/packs/recorder/ui/recorder/TypedContext';
import { createTyped } from '../../../astrid/packs/recorder/ui/recorder/typed';
import { PickupsView } from '../../../astrid/packs/recorder/ui/recorder/views/pickups/PickupsView';
import {
  PANEL,
  PICKUPS_VIEW,
  all,
  blur,
  byText,
  click,
  inside,
  field,
  find,
  mountPanel,
  seedScript,
  settle,
  storedScript,
  typeInto,
  words,
  edited,
  sampleScript,
  type Mounted,
} from './panelHarness';
import { fakeDocuments } from './documentsFake';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

let mounted: Mounted | null = null;

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

/** The sample script with three pickups: two open, one already read. */
function withPickups() {
  const pickup = (
    id: string,
    lineId: string,
    title: string,
    textOverride: string | null,
    status: 'open' | 'recorded' | 'dismissed',
  ) => ({
    id,
    line_id: lineId,
    title,
    text_override: textOverride,
    points: null,
    direction: null,
    target_seconds: null,
    status,
  });
  return edited(
    sampleScript(),
    { op: 'insert-pickup', at: 0, pickup: pickup('pu3', 'l3', 'Already read', null, 'recorded') },
    { op: 'insert-pickup', at: 1, pickup: pickup('pu1', 'l2', 'Softer read', 'The vice came with the bench, years ago.', 'open') },
    { op: 'insert-pickup', at: 2, pickup: pickup('pu2', 'l1', 'Quieter', null, 'open') },
  );
}

async function openPickups(script = withPickups()): Promise<Mounted> {
  const documents = fakeDocuments();
  seedScript(documents, script);
  const panel = mountPanel({ documents });
  await settle();
  click(byText('button', 'Pickups (2)'));
  return panel;
}

const order = (): (string | null)[] => all('[data-pickup]').map((article) => article.getAttribute('data-pickup'));

describe('the pickups view', () => {
  it('reads the open pickups first, then the ones read and set aside', async () => {
    mounted = await openPickups();

    // Open ones first, in the order their lines are read: l1, then l2, then l3.
    expect(order()).toEqual(['pu2', 'pu1', 'pu3']);
    expect(words(find(PICKUPS_VIEW))).toContain('Quieter');
    expect(words(find(PICKUPS_VIEW))).toContain('Card 1 — The bench');
    expect(words(find(PANEL))).toContain('Pickups (2)');
  });

  it('edits the replacement words in place, and the words to read follow', async () => {
    mounted = await openPickups();

    // The first open pickup reads its card's line as it stands.
    const first = find('[data-pickup="pu2"]');
    expect(words(first)).toContain('This bench has been here for years.');

    click(field('Replacement words'));
    typeInto(field('Replacement words'), 'This bench is older than the room.');
    blur(field('Replacement words'));
    await settle();

    const stored = await storedScript(mounted.documents);
    expect(stored.pickups.find((pickup) => pickup.id === 'pu2')!.text_override).toBe(
      'This bench is older than the room.',
    );
    // The person's own words are shown once — the words to read and the words to
    // edit are the same field — with the card's line quietly underneath them.
    const own = find('[data-pickup="pu2"]');
    expect(words(own)).toContain('This bench is older than the room.');
    expect(words(own).split('This bench is older than the room.').length - 1).toBe(1);
    expect(words(own)).toContain('The card says: This bench has been here for years.');

    // The line it replaces is untouched: a pickup never rewrites the script.
    expect(stored.cards[0]!.lines[0]!.text).toBe('This bench has been here for years.');

    // Putting the card's words back is one action, and is stored as no override.
    click(inside(find('[data-pickup="pu2"]'), 'button', 'Use the card’s words'));
    await settle();
    expect((await storedScript(mounted.documents)).pickups.find((pickup) => pickup.id === 'pu2')!.text_override).toBeNull();
    expect(words(find('[data-pickup="pu2"]'))).toContain('This bench has been here for years.');
    expect(words(find('[data-pickup="pu2"]'))).not.toContain('Use the card’s words');
    // With no words of its own the pickup reads the card's line, and the card's line
    // is not repeated a second time below it.
    expect(words(find('[data-pickup="pu2"]'))).not.toContain('The card says:');
  });

  it('marks a pickup recorded, dismisses it and reopens it, storing each decision', async () => {
    mounted = await openPickups();
    const documents = mounted.documents;
    const status = async (id: string): Promise<string> =>
      (await storedScript(documents)).pickups.find((pickup) => pickup.id === id)?.status ?? 'gone';

    click(inside(find('[data-pickup="pu2"]'), 'button', 'Mark recorded'));
    await settle();
    expect(await status('pu2')).toBe('recorded');
    expect(order()).toEqual(['pu1', 'pu2', 'pu3']);
    expect(words(find(PANEL))).toContain('Pickups (1)');

    click(inside(find('[data-pickup="pu2"]'), 'button', 'Reopen'));
    await settle();
    expect(await status('pu2')).toBe('open');
    expect(order()).toEqual(['pu2', 'pu1', 'pu3']);

    click(inside(find('[data-pickup="pu2"]'), 'button', 'Dismiss'));
    await settle();
    expect(await status('pu2')).toBe('dismissed');
    // Recorded ones come before the ones set aside, and both after the open ones.
    expect(order()).toEqual(['pu1', 'pu3', 'pu2']);

    click(inside(find('[data-pickup="pu2"]'), 'button', 'Reopen'));
    await settle();
    expect(await status('pu2')).toBe('open');
  });

  it('says plainly when the line a pickup replaces has gone, and keeps its words', () => {
    // A stored script cannot be in this state — the pack refuses to write or
    // open one — so the view is rendered on it directly, to prove it neither
    // hides the pickup nor invents words for it.
    const stored = withPickups();
    const gone = { ...stored, cards: stored.cards.filter((card) => card.id !== 'c1') };
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    act(() => {
      root.render(
        createElement(
          TypedContext.Provider,
          { value: { typed: createTyped(), documentId: 'document:script-1' } },
          createElement(PickupsView, { script: gone, big: false, onEdit: () => [] }),
        ) as ReactElement,
      );
    });

    const pickup = container.querySelector<HTMLElement>('[data-pickup="pu1"]')!;
    expect(words(pickup)).toContain('no longer in the script');
    expect(words(pickup)).toContain('The vice came with the bench, years ago.');
    expect(pickup.textContent).not.toContain('Mark recorded');
    expect(container.querySelector('[data-pickup="pu2"]')).not.toBeNull();

    act(() => root.unmount());
    container.remove();
  });
});
