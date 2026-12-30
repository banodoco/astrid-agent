// @vitest-environment jsdom
/**
 * The Script view, through the panel the host mounts.
 *
 * What a person does here, held to what they get: a script pasted into a project
 * with none becomes cards and is stored; words are clicked and typed over in
 * place, committed on blur or Cmd/Ctrl+Enter, and put back untouched on Escape;
 * a save that is refused keeps the words on screen with the reason; an edit the
 * agent made through the same document and a pickup made in the panel both
 * survive the next read; a save that finds the stored script changed shows both
 * versions and writes neither until a person chooses; and the draft and the
 * rehearsal position survive the panel moving into full screen.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  CONFLICT,
  PANEL,
  POSITION,
  PROBLEM,
  REHEARSE,
  SCRIPT_VIEW,
  START,
  blur,
  byText,
  click,
  field,
  find,
  focus,
  mountPanel,
  press,
  seedScript,
  settle,
  storedScript,
  typeInto,
  windowFocus,
  words,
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
  vi.restoreAllMocks();
});

describe('the script view', () => {
  it('pastes a script into an empty project and keeps it as cards', async () => {
    mounted = mountPanel();
    await settle();
    expect(find(START)).not.toBeNull();

    typeInto(
      field('Paste a script'),
      ['# Bench build', '## 1 The bench', 'This bench has been here for years.', 'The vice came with it.'].join('\n'),
    );
    click(byText('button', 'Make script'));
    await settle();

    expect(document.querySelector(START)).toBeNull();
    const stored = await storedScript(mounted.documents);
    expect(stored.title).toBe('Bench build');
    expect(stored.cards).toHaveLength(1);
    expect(stored.cards[0]!.lines.map((line) => line.text)).toEqual([
      'This bench has been here for years.',
      'The vice came with it.',
    ]);
    expect(words(SCRIPT_VIEW)).toContain('This bench has been here for years.');
  });

  it('refuses a paste with no words, keeping what was typed', async () => {
    mounted = mountPanel();
    await settle();

    typeInto(field('Paste a script'), '   \n  \n');
    click(byText('button', 'Make script'));
    await settle();

    expect(words(START)).toMatch(/nothing to paste/i);
    expect((field('Paste a script') as HTMLTextAreaElement).value).toBe('   \n  \n');
    expect((await mounted.documents.list('recorder.script', {})).items).toHaveLength(0);
  });

  it('edits a line where it is read, and the next reader sees the stored words', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'This bench has been here for thirty years.');
    blur(field('Line 1a'));
    await settle();

    const stored = await storedScript(documents);
    expect(stored.cards[0]!.lines[0]!.text).toBe('This bench has been here for thirty years.');
    // Everything else is exactly as it was: one edit changes one line.
    expect(stored.cards[0]!.lines[1]!.text).toBe('The vice came with it.');
    expect(stored.cards[1]!.title).toBe('The vice');

    mounted.unmount();
    mounted = mountPanel({ documents });
    await settle();
    expect(words(SCRIPT_VIEW)).toContain('This bench has been here for thirty years.');
  });

  it('commits on Cmd+Enter, and Escape puts the stored words back', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'Never mind.');
    press('Escape', { target: field('Line 1a') });
    await settle();

    expect(words(SCRIPT_VIEW)).toContain('This bench has been here for years.');
    expect(words(SCRIPT_VIEW)).not.toContain('Never mind.');
    expect((await storedScript(documents)).cards[0]!.lines[0]!.text).toBe('This bench has been here for years.');

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'A second attempt.');
    press('Enter', { target: field('Line 1a'), meta: true });
    await settle();

    expect((await storedScript(documents)).cards[0]!.lines[0]!.text).toBe('A second attempt.');
    expect(words(SCRIPT_VIEW)).toContain('A second attempt.');
  });

  it('keeps words the format will not take, says why, and writes nothing', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    const tooLong = 'x'.repeat(2001);
    click(field('Line 1a'));
    typeInto(field('Line 1a'), tooLong);
    blur(field('Line 1a'));
    await settle();

    expect(words(PROBLEM)).toMatch(/2000/);
    expect(words(SCRIPT_VIEW)).toContain('x'.repeat(40));
    expect((await storedScript(documents)).cards[0]!.lines[0]!.text).toBe('This bench has been here for years.');
  });

  it('keeps the agent’s card and the panel’s pickup when both write to one script', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    // The agent adds a card of its own through the same document, as it would.
    const read = await storedScript(documents);
    documents.write('document:script-1', {
      ...read,
      cards: [
        ...read.cards,
        {
          id: 'c9',
          label: '9',
          title: 'Numbers',
          lines: [{ id: 'l9', label: '9a', text: 'Nine of them, all told.' }],
          points: [],
          direction: null,
          target_seconds: 4,
          visual: null,
        },
      ],
    });

    // The window comes back, so the panel reads again and shows the agent's card.
    windowFocus();
    await settle();
    expect(words(SCRIPT_VIEW)).toContain('Nine of them, all told.');
    expect(words(SCRIPT_VIEW)).toContain('Numbers');

    // The person makes a pickup of a line the agent never touched.
    click('[aria-label="Pickup 1b"]');
    await settle();

    const stored = await storedScript(documents);
    expect(stored.cards.map((card) => card.id)).toEqual(['c1', 'c2', 'c9']);
    expect(stored.pickups.map((pickup) => pickup.line_id)).toEqual(['l2']);
    expect(stored.cards[0]!.lines[1]!.text).toBe('The vice came with it.');
  });

  it('shows both versions of a line two writers changed, and writes neither', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    const read = await storedScript(documents);
    documents.write('document:script-1', {
      ...read,
      cards: read.cards.map((card) =>
        card.id === 'c1'
          ? { ...card, lines: card.lines.map((line) => (line.id === 'l1' ? { ...line, text: 'The agent got here first.' } : line)) }
          : card,
      ),
    });

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'The person wrote this.');
    blur(field('Line 1a'));
    await settle();

    const conflict = find(CONFLICT);
    expect(words(conflict)).toContain('Yours: The person wrote this.');
    expect(words(conflict)).toContain('Stored: The agent got here first.');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
    expect((await storedScript(documents)).cards[0]!.lines[0]!.text).toBe('The agent got here first.');

    // Keep mine: the person's words are the ones written, and nothing else moves.
    click(byText('button', 'Keep mine'));
    await settle();

    expect(document.querySelector(CONFLICT)).toBeNull();
    const kept = await storedScript(documents);
    expect(kept.cards[0]!.lines[0]!.text).toBe('The person wrote this.');
    expect(kept.cards[0]!.lines[1]!.text).toBe('The vice came with it.');
    expect(kept.cards[1]!.title).toBe('The vice');
  });

  it('uses the stored script when the person chooses theirs, and writes nothing', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    const read = await storedScript(documents);
    documents.write('document:script-1', {
      ...read,
      cards: read.cards.map((card) =>
        card.id === 'c1'
          ? { ...card, lines: card.lines.map((line) => (line.id === 'l1' ? { ...line, text: 'The agent got here first.' } : line)) }
          : card,
      ),
    });

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'The person wrote this.');
    blur(field('Line 1a'));
    await settle();
    expect(find(CONFLICT)).not.toBeNull();

    click(byText('button', 'Use theirs'));
    await settle();

    expect(document.querySelector(CONFLICT)).toBeNull();
    expect(words(SCRIPT_VIEW)).toContain('The agent got here first.');
    expect(words(SCRIPT_VIEW)).not.toContain('The person wrote this.');
    expect((await storedScript(documents)).cards[0]!.lines[0]!.text).toBe('The agent got here first.');
  });

  it('keeps the unsaved words and the rehearsal position through full screen', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    // A write that cannot go through leaves the person's words as a draft.
    vi.spyOn(documents, 'update').mockRejectedValue(new Error('the connection went away'));
    click(field('Line 1b'));
    typeInto(field('Line 1b'), 'The vice came with the bench.');
    blur(field('Line 1b'));
    await settle();

    expect(words(PROBLEM)).toContain('the connection went away');
    expect(words(SCRIPT_VIEW)).toContain('The vice came with the bench.');
    expect(words(PROBLEM)).toMatch(/nothing was written/i);

    // Rehearse the second of two cards, and move the panel into full screen
    // while it is there: the panel's own node moves, so nothing is rebuilt.
    click(byText('button', 'Rehearse'));
    focus(REHEARSE);
    press('ArrowRight');
    expect(words(find(POSITION))).toBe('2 of 2');

    mounted.fullscreen();
    expect(find('[role="dialog"]').contains(find(PANEL))).toBe(true);
    expect(words(find(POSITION))).toBe('2 of 2');

    mounted.exitFullscreen();
    expect(words(find(POSITION))).toBe('2 of 2');

    click(byText('button', 'Script'));
    expect(words(SCRIPT_VIEW)).toContain('The vice came with the bench.');
  });
});
