// @vitest-environment jsdom
/**
 * A person and an agent edit the same scripts at once, with slow and lost replies,
 * refreshes and switches between scripts, from a fixed seed.
 *
 * Two things must hold however the steps interleave:
 *
 * - no write ever replaces words the person never saw. The agent's words are
 *   numbered `G1`, `G2`…; a write that takes one away must come after the person
 *   had it on screen — read, or offered in a "Keep mine" question;
 * - everything the person typed (`P1`, `P2`…) ends up stored, or is still on
 *   screen to copy: nothing is dropped silently.
 *
 * The run is deterministic and fast: no timers, the stand-in documents answer
 * at once unless a step holds or loses a reply.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  CONFLICT,
  TEXT_CONFLICT,
  all,
  blur,
  click,
  edited,
  field,
  mountPanel,
  sampleScript,
  seedScript,
  settle,
  typeInto,
  windowFocus,
  type Mounted,
} from './panelHarness';
import { fakeDocuments, type FakeDocuments } from './documentsFake';
import type { Script } from '../../../astrid/packs/recorder/ui/recorder/script';
import { act } from 'react';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

/** A small, well-known generator, so a seed always means the same run. */
function generator(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let mixed = Math.imul(state ^ (state >>> 15), 1 | state);
    mixed = (mixed + Math.imul(mixed ^ (mixed >>> 7), 61 | mixed)) ^ mixed;
    return ((mixed ^ (mixed >>> 14)) >>> 0) / 4294967296;
  };
}

const DOCUMENTS = ['document:a', 'document:b'] as const;
const LINES = ['l1', 'l2', 'l3'] as const;

type Mode = 'normal' | 'held-before' | 'held-after' | 'lost';

/** The numbered words (`G7`, `P3`) in some text. */
const tokens = (text: string, letter: 'G' | 'P'): string[] => text.match(new RegExp(`${letter}\\d+`, 'g')) ?? [];

const lineTexts = (script: Script): string[] => script.cards.flatMap((card) => card.lines.map((line) => line.text));

/** Everything a person can read on the panel, typed words included. */
function screen(): string {
  const fields = all('input, textarea').map((element) => (element as HTMLInputElement).value);
  return [document.body.textContent ?? '', ...fields].join('\n');
}

let mounted: Mounted | null = null;

afterEach(() => {
  mounted?.unmount();
  mounted = null;
});

async function run(seed: number, steps: number): Promise<void> {
  const next = generator(seed);
  const pick = <T,>(items: readonly T[]): T => items[Math.floor(next() * items.length)]!;
  const documents: FakeDocuments = fakeDocuments();
  DOCUMENTS.forEach((id, index) =>
    seedScript(documents, { ...sampleScript(), title: index === 0 ? 'Alpha' : 'Beta' }, id),
  );

  const seen = new Set<string>();
  const typed: string[] = [];
  // Every one of the person's words that reached a stored script, even if a reply was lost.
  const stored = new Set<string>();
  const violations: string[] = [];
  const held: (() => void)[] = [];
  let mode: Mode = 'normal';
  let agentWords = 0;
  let personWords = 0;

  const sample = (): void => {
    for (const token of tokens(screen(), 'G')) seen.add(token);
  };

  const surface = {
    ...documents,
    async update(id: string, content: unknown, version: number) {
      const used = mode;
      mode = 'normal';
      if (used === 'held-before') await new Promise<void>((resolve) => held.push(resolve));
      const before = documents.stored(id);
      if (before !== undefined && before.version === version) {
        const after = new Set(tokens(lineTexts(content as Script).join('\n'), 'G'));
        for (const token of tokens(lineTexts(before.content as Script).join('\n'), 'G')) {
          if (!after.has(token) && !seen.has(token)) {
            violations.push(`${id} v${version}: wrote over ${token}, which the person had not seen`);
          }
        }
      }
      const written = await documents.update(id, content, version);
      for (const token of tokens(JSON.stringify(content), 'P')) stored.add(token);
      if (used === 'held-after') await new Promise<void>((resolve) => held.push(resolve));
      if (used === 'lost') throw new Error('the reply was lost');
      return written;
    },
  } as FakeDocuments;

  mounted = mountPanel({ documents: surface });
  await settle();
  sample();

  const openFields = (): HTMLElement[] =>
    all('textarea, input[type="text"]').filter((element) => element.getAttribute('aria-label')?.startsWith('Line '));
  const blurAll = (): void => {
    for (const element of openFields()) blur(element);
  };
  const lineButtons = (): HTMLElement[] =>
    all('button').filter((button) => button.getAttribute('aria-label')?.startsWith('Line '));
  const release = async (): Promise<void> => {
    for (const go of held.splice(0)) go();
    await settle();
  };

  for (let step = 0; step < steps; step += 1) {
    const roll = next();
    if (roll < 0.28) {
      const target = pick(lineButtons());
      if (target !== undefined) {
        blurAll();
        const label = target.getAttribute('aria-label')!;
        click(target);
        personWords += 1;
        const token = `P${personWords}`;
        typed.push(token);
        // The person's words build on what they were reading, so earlier words are not
        // their own replacement; an agent's words they were shown stay in what they write.
        typeInto(field(label), `${(field(label) as HTMLTextAreaElement).value} ${token}`);
        if (next() < 0.75) blur(field(label));
      }
    } else if (roll < 0.5) {
      const id = pick(DOCUMENTS);
      const stored = documents.stored(id)!.content as Script;
      const lineId = pick(LINES);
      if (stored.cards.some((card) => card.lines.some((line) => line.id === lineId))) {
        agentWords += 1;
        documents.write(id, edited(stored, { op: 'edit-line', lineId, patch: { text: `G${agentWords}` } }));
      }
    } else if (roll < 0.54) {
      const id = pick(DOCUMENTS);
      const stored = documents.stored(id)!.content as Script;
      const lineId = pick(LINES);
      if (stored.cards.some((card) => card.lines.some((line) => line.id === lineId))) {
        documents.write(id, edited(stored, { op: 'delete-line', lineId }));
      }
    } else if (roll < 0.66) {
      windowFocus();
    } else if (roll < 0.74) {
      blurAll();
      const select = field('Script') as unknown as HTMLSelectElement;
      const other = DOCUMENTS.find((id) => id !== select.value)!;
      act(() => {
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(select, other);
        select.dispatchEvent(new Event('change', { bubbles: true }));
      });
    } else if (roll < 0.82) {
      const choice = all('button').find(
        (button) =>
          button.textContent?.trim() === 'Keep mine' &&
          (document.querySelector(CONFLICT)?.contains(button) || document.querySelector(TEXT_CONFLICT)?.contains(button)),
      );
      if (choice !== undefined) click(choice);
    } else if (roll < 0.9) {
      mode = pick<Mode>(['held-before', 'held-after', 'lost']);
    } else if (roll < 0.95) {
      await release();
    }
    if (next() < 0.7) await settle();
    sample();
  }

  // Let everything in flight finish, and read the panel as the person would.
  mode = 'normal';
  await release();
  blurAll();
  await settle();
  windowFocus();
  await settle();
  await release();
  sample();

  expect(violations).toEqual([]);
  const visible = new Set(tokens(screen(), 'P'));
  const lost = typed.filter((token) => !stored.has(token) && !visible.has(token));
  expect(lost).toEqual([]);
}

describe('a person and an agent editing at once', () => {
  it.each([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])('overwrites nothing unseen and drops nothing typed, seed %i', async (seed) => {
    await run(seed, 40);
  });
});
