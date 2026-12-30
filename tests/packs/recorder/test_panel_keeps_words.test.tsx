// @vitest-environment jsdom
/**
 * What a person has typed, and what the panel does when the script moves under
 * it: words in a field or a paste box survive a refresh, a change of view and
 * the line they belong to moving or going; opening, creating and switching never
 * replace unsaved work and ignore what was superseded; a script is made once,
 * complete, and its input is cleared only when it is stored; and what is unsaved
 * or being written is reported to the editor.
 *
 * Everything is driven through the panel the host mounts, with the same document
 * stand-in the other panel tests use.
 */
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  BROKEN,
  CONFLICT,
  NOTICE,
  PROBLEM,
  SCRIPT_VIEW,
  START,
  TEXT_CONFLICT,
  blur,
  byText,
  chooseFile,
  click,
  edited,
  field,
  find,
  mountPanel,
  sampleScript,
  seedScript,
  settle,
  storedScript,
  typeInto,
  windowFocus,
  words,
  type Mounted,
} from './panelHarness';
import { fakeDocuments, type FakeDocuments } from './documentsFake';
import { SCRIPT_KIND, type Script, type ScriptCard } from '../../../astrid/packs/recorder/ui/recorder/script';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

const ORPHAN = '[data-testid="astrid-recorder-orphan"]';
const ID = 'document:script-1';

let mounted: Mounted | null = null;

afterEach(() => {
  mounted?.unmount();
  mounted = null;
  vi.restoreAllMocks();
});

/** Another writer changes the stored script, as an agent through the same documents would. */
function agentWrites(documents: FakeDocuments, ...edits: Parameters<typeof edited>[1][]): void {
  documents.write(ID, edited(documents.stored(ID)!.content as Script, ...edits));
}

/** A surface whose `method` waits for `release()` before it goes through, one call at a time. */
function holding(documents: FakeDocuments, method: 'get' | 'create' | 'update', match: (args: unknown[]) => boolean = () => true) {
  const waiting: { readonly args: unknown[]; readonly go: () => void }[] = [];
  const surface = {
    ...documents,
    [method]: (...args: unknown[]) => {
      if (!match(args)) return (documents[method] as (...rest: unknown[]) => unknown)(...args);
      return new Promise((resolve, reject) => {
        waiting.push({
          args,
          go: () => {
            Promise.resolve((documents[method] as (...rest: unknown[]) => unknown)(...args)).then(resolve, reject);
          },
        });
      });
    },
  } as FakeDocuments;
  return {
    surface,
    waiting: () => waiting.length,
    /** Let the call asked for at `index` through. */
    release: async (index = 0) => {
      const [call] = waiting.splice(index, 1);
      call!.go();
      await settle();
    },
  };
}

/** Pick a script in the picker by its document, as two equal titles leave no other way. */
function chooseById(documentId: string): void {
  const select = field('Script') as unknown as HTMLSelectElement;
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(select, documentId);
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

function twoScripts(documents: FakeDocuments): void {
  seedScript(documents, { ...sampleScript(), title: 'The older one' }, 'document:older');
  seedScript(documents, { ...sampleScript(), title: 'The newer one' }, 'document:newer');
}

const failingWrites = (documents: FakeDocuments) =>
  vi.spyOn(documents, 'update').mockRejectedValue(new Error('the connection went away'));

describe('words typed into a field', () => {
  it('stay on screen, to copy or let go, when an agent takes their line out', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();

    click(field('Line 1b'));
    typeInto(field('Line 1b'), 'Words typed for a line that is about to go.');
    agentWrites(documents, { op: 'delete-line', lineId: 'l2' });
    windowFocus();
    await settle();

    const kept = find(ORPHAN);
    expect(words(kept)).toContain('Line 1b is no longer in the script');
    expect((field('Words for Line 1b') as HTMLTextAreaElement).value).toBe('Words typed for a line that is about to go.');
    expect(document.querySelector('[aria-label="Line 1b"]')).toBeNull();

    click(byText('button', 'Let go of these words'));
    expect(document.querySelector(ORPHAN)).toBeNull();
  });

  it('stay in the field when the line moves to another card', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();

    click(field('Line 1b'));
    typeInto(field('Line 1b'), 'Typed before the line moved.');
    const stored = documents.stored(ID)!.content as Script;
    const moved = stored.cards[0]!.lines[1]!;
    documents.write(ID, {
      ...stored,
      cards: [
        { ...stored.cards[0]!, lines: [stored.cards[0]!.lines[0]!] },
        { ...stored.cards[1]!, lines: [...stored.cards[1]!.lines, moved] },
      ] as ScriptCard[],
    });
    windowFocus();
    await settle();

    expect(document.querySelector(ORPHAN)).toBeNull();
    expect((field('Line 1b') as HTMLTextAreaElement).value).toBe('Typed before the line moved.');
    expect(find('[data-testid="astrid-recorder-script"] article:nth-of-type(2)').contains(field('Line 1b'))).toBe(true);
  });

  it('stay in the field through another view, and an open question stays asked', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'Half a thought');
    click(byText('button', 'Rehearse'));
    click(byText('button', 'Script'));
    expect((field('Line 1a') as HTMLTextAreaElement).value).toBe('Half a thought');

    // A choice between two versions of this line is not lost to a change of view either.
    click(field('Line 1b'));
    typeInto(field('Line 1b'), 'The person wrote this.');
    agentWrites(documents, { op: 'edit-line', lineId: 'l2', patch: { text: 'The agent wrote this.' } });
    windowFocus();
    await settle();
    blur(field('Line 1b'));
    expect(words(find(TEXT_CONFLICT))).toContain('Stored: The agent wrote this.');

    click(byText('button', 'Rehearse'));
    click(byText('button', 'Script'));
    expect(words(find(TEXT_CONFLICT))).toContain('Yours: The person wrote this.');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
  });

  it('are asked about again, not answered, when the stored words change once more', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();
    click(field('Line 1b'));
    typeInto(field('Line 1b'), 'The person wrote this.');
    agentWrites(documents, { op: 'edit-line', lineId: 'l2', patch: { text: 'The agent wrote this.' } });
    windowFocus();
    await settle();
    blur(field('Line 1b'));

    agentWrites(documents, { op: 'edit-line', lineId: 'l2', patch: { text: 'The agent wrote this instead.' } });
    windowFocus();
    await settle();
    click(byText('button', 'Keep mine'));
    await settle();

    // Keep mine was about "The agent wrote this."; it now shows the newer words and asks again.
    expect(words(find(TEXT_CONFLICT))).toContain('Stored: The agent wrote this instead.');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
    click(byText('button', 'Keep mine'));
    await settle();
    expect((await storedScript(documents)).cards[0]!.lines[1]!.text).toBe('The person wrote this.');
  });

  it('are kept in a pickup’s replacement field when the view changes', async () => {
    const documents = fakeDocuments();
    seedScript(
      documents,
      edited(sampleScript(), {
        op: 'insert-pickup',
        at: 0,
        pickup: {
          id: 'pu1',
          line_id: 'l2',
          title: 'Softer read',
          text_override: null,
          points: null,
          direction: null,
          target_seconds: null,
          status: 'open',
        },
      }),
      ID,
    );
    mounted = mountPanel({ documents });
    await settle();
    click(byText('button', 'Pickups (1)'));
    click(field('Replacement words'));
    typeInto(field('Replacement words'), 'Said more quietly.');

    click(byText('button', 'Script'));
    click(byText('button', 'Pickups (1)'));

    expect((field('Replacement words') as HTMLTextAreaElement).value).toBe('Said more quietly.');
  });
});

describe('text in a paste box', () => {
  it('stays through a change of view and a refusal, and is emptied only when stored', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();

    typeInto(field('Paste more script'), '   ');
    click(byText('button', 'Add cards'));
    await settle();
    expect((field('Paste more script') as HTMLTextAreaElement).value).toBe('   ');

    typeInto(field('Paste more script'), '## 3 The drawer\nIt sticks in the damp.');
    click(byText('button', 'Rehearse'));
    click(byText('button', 'Script'));
    expect((field('Paste more script') as HTMLTextAreaElement).value).toContain('It sticks in the damp.');

    click(byText('button', 'Add cards'));
    await settle();
    expect((field('Paste more script') as HTMLTextAreaElement).value).toBe('');
    expect((await storedScript(documents)).cards).toHaveLength(3);
  });

  it('keeps what was typed while the cards were being stored', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();

    typeInto(field('Paste more script'), '## 3 The drawer\nIt sticks.');
    click(byText('button', 'Add cards'));
    typeInto(field('Paste more script'), '## 3 The drawer\nIt sticks.\nAnd then some more.');
    await settle();

    expect((field('Paste more script') as HTMLTextAreaElement).value).toContain('And then some more.');
  });

  it('refuses a card past the script’s limit before anything changes, and keeps the text', async () => {
    const documents = fakeDocuments();
    const full: Script = {
      ...sampleScript(),
      cards: Array.from({ length: 200 }, (_, index) => ({
        id: `c${index + 1}`,
        label: String(index + 1),
        title: `Card ${index + 1}`,
        lines: [{ id: `l${index + 1}`, label: `${index + 1}a`, text: `Words ${index + 1}` }],
        points: [],
        direction: null,
        target_seconds: null,
        visual: null,
      })),
    };
    seedScript(documents, full, ID);
    mounted = mountPanel({ documents });
    await settle();

    typeInto(field('Paste more script'), '## 201 One too many\nWords that do not fit.');
    click(byText('button', 'Add cards'));
    await settle();

    expect(words(SCRIPT_VIEW)).toMatch(/at most 200/);
    expect((field('Paste more script') as HTMLTextAreaElement).value).toContain('Words that do not fit.');
    expect(documents.updates).toHaveLength(0);
    expect((await storedScript(documents)).cards).toHaveLength(200);
  });
});

describe('opening, creating and switching', () => {
  it('does not let a new script replace one whose save failed', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();
    failingWrites(documents);
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'Words that could not be saved.');
    blur(field('Line 1a'));
    await settle();

    click(byText('button', 'New script'));
    typeInto(field('Paste a script'), '## 1 A fresh start\nSomething else entirely.');
    click(byText('button', 'Make script'));
    await settle();

    expect(words(START)).toMatch(/words that have not been saved yet/i);
    expect((field('Paste a script') as HTMLTextAreaElement).value).toContain('Something else entirely.');
    expect((await documents.list(SCRIPT_KIND, {})).items).toHaveLength(1);
    click(byText('button', 'Back to “Bench build”'));
    expect(words(SCRIPT_VIEW)).toContain('Words that could not be saved.');
  });

  it('does not open a script whose read came back after words were typed in the open one', async () => {
    const documents = fakeDocuments();
    twoScripts(documents);
    failingWrites(documents);
    const slow = holding(documents, 'get', (args) => args[0] === 'document:older');
    mounted = mountPanel({ documents: slow.surface });
    await settle();
    expect(words(SCRIPT_VIEW)).toContain('The newer one');

    chooseById('document:older');
    await settle();
    expect(slow.waiting()).toBe(1);
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'Typed while the other was opening.');
    blur(field('Line 1a'));
    await settle();
    await slow.release();

    expect(words(SCRIPT_VIEW)).toContain('The newer one');
    expect(words(SCRIPT_VIEW)).toContain('Typed while the other was opening.');
    expect(words(NOTICE)).toMatch(/not been saved yet/i);
  });

  it('opens the script asked for last when the reads come back out of order', async () => {
    const documents = fakeDocuments();
    seedScript(documents, { ...sampleScript(), title: 'The third one' }, 'document:third');
    twoScripts(documents);
    const slow = holding(documents, 'get', (args) => args[0] === 'document:older' || args[0] === 'document:third');
    mounted = mountPanel({ documents: slow.surface });
    await settle();

    chooseById('document:older');
    chooseById('document:third');
    await settle();
    expect(slow.waiting()).toBe(2);
    await slow.release(1);
    await slow.release(0);

    expect(words(SCRIPT_VIEW)).toContain('The third one');
    expect((field('Script') as unknown as HTMLSelectElement).value).toBe('document:third');
  });

  it('selects by document, so two scripts with the same title are told apart', async () => {
    const documents = fakeDocuments();
    seedScript(documents, { ...sampleScript(), title: 'Draft' }, 'document:one');
    seedScript(
      documents,
      { ...sampleScript(), title: 'Draft', cards: sampleScript().cards.slice(0, 1) },
      'document:two',
    );
    mounted = mountPanel({ documents });
    await settle();
    expect((field('Script') as unknown as HTMLSelectElement).value).toBe('document:two');
    expect(words(SCRIPT_VIEW)).not.toContain('The vice came with it.'.replace('came', 'opens'));

    chooseById('document:one');
    await settle();

    expect((field('Script') as unknown as HTMLSelectElement).value).toBe('document:one');
    expect(document.querySelectorAll('[data-testid="astrid-recorder-script"] article')).toHaveLength(2);
  });

  it('puts a script away with its project, and writes nothing into the other one', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    let project = 'project-1';
    failingWrites(documents);
    // Only the first project has scripts: the stand-in does not scope its documents.
    const surface = {
      ...documents,
      list: async (...args: Parameters<FakeDocuments['list']>) =>
        project === 'project-1' ? documents.list(...args) : { items: [], next_cursor: null },
    } as FakeDocuments;
    mounted = mountPanel({ documents: surface, project: () => project });
    await settle();
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'Unsaved in the first project.');
    blur(field('Line 1a'));
    await settle();
    expect(mounted.reports[mounted.reports.length - 1]).toEqual({ writing: false, unsaved: true });

    project = 'project-2';
    windowFocus();
    await settle();

    expect(words(NOTICE)).toMatch(/different project.*not been saved were not written to this project/i);
    expect(document.querySelector(SCRIPT_VIEW)).toBeNull();
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
  });
});

describe('making a script', () => {
  const TEXT = '# Bench build\n## 1 The bench\nThis bench has been here for years.';

  it('makes it once and complete, under one id, when the first answer was lost', async () => {
    const documents = fakeDocuments();
    const create = documents.create.bind(documents);
    let lost = true;
    const surface = {
      ...documents,
      create: async (...args: Parameters<typeof create>) => {
        const made = await create(...args);
        if (lost) {
          lost = false;
          throw new Error('the reply was lost');
        }
        return made;
      },
    } as FakeDocuments;
    mounted = mountPanel({ documents: surface });
    await settle();
    typeInto(field('Paste a script'), TEXT);

    click(byText('button', 'Make script'));
    await settle();
    expect(words(START)).toMatch(/your text is still here/i);
    expect((field('Paste a script') as HTMLTextAreaElement).value).toBe(TEXT);

    click(byText('button', 'Make script'));
    await settle();

    const items = (await documents.list(SCRIPT_KIND, {})).items;
    expect(items).toHaveLength(1);
    // One write, complete: version 1 holds the cards, and nothing was filled in afterwards.
    expect(items[0]!.version).toBe(1);
    expect((items[0]!.content as Script).cards).toHaveLength(1);
    expect(document.querySelector(START)).toBeNull();
    expect(words(SCRIPT_VIEW)).toContain('This bench has been here for years.');
  });

  it('keeps what is typed while it is being created, and clears only what was made', async () => {
    const documents = fakeDocuments();
    const slow = holding(documents, 'create');
    mounted = mountPanel({ documents: slow.surface });
    await settle();
    typeInto(field('Paste a script'), TEXT);
    click(byText('button', 'Make script'));
    await settle();
    expect(slow.waiting()).toBe(1);

    typeInto(field('Paste a script'), `${TEXT}\nAnd one more thing.`);
    await slow.release();

    // The script is made and shown; the words typed since are still in the box.
    expect(document.querySelector(START)).toBeNull();
    click(byText('button', 'New script'));
    expect((field('Paste a script') as HTMLTextAreaElement).value).toContain('And one more thing.');
  });

  it('refuses an import that would pass the script’s card limit, and creates nothing', async () => {
    const stages = Array.from({ length: 201 }, (_, index) => ({
      cues: `A${index + 1}`,
      title: `Stage ${index + 1}`,
      heading: 'Where the work happens',
      leadIn: '',
      points: ['Never rush.'],
      focus: ['Never rush'],
      direction: 'Flat, no hurry.',
      screen: 'Wide view',
      seconds: 3,
      part: 'Open',
      script: { [`A${index + 1}`]: `Words ${index + 1}.` },
    }));
    const cues = {
      project: 'Too big',
      order: ['open'],
      cuts: [],
      sections: [{ id: 'open', name: 'Everything', stages }],
    };
    const documents = fakeDocuments();
    mounted = mountPanel({ documents });
    await settle();

    chooseFile('[aria-label="Cue file"]', 'cues.json', JSON.stringify(cues));
    await settle();
    expect(words(find('[data-testid="astrid-recorder-import-preview"]'))).toContain('201 cards');
    click(byText('button', 'Create'));
    await settle();

    // Nothing was made, and the import is still there to be cancelled or fixed.
    expect(words(find(PROBLEM))).toMatch(/200/);
    expect(find('[data-testid="astrid-recorder-import-preview"]')).not.toBeNull();
    expect((await documents.list(SCRIPT_KIND, {})).items).toHaveLength(0);
    expect(document.querySelector(BROKEN)).toBeNull();
  });
});

describe('what the editor is told', () => {
  it('hears of a write in flight, of unsaved words, and that the work is done', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    const slow = holding(documents, 'update');
    mounted = mountPanel({ documents: slow.surface });
    await settle();

    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'Typed, not yet stored.');
    expect(mounted.reports[mounted.reports.length - 1]).toEqual({ writing: false, unsaved: true });
    blur(field('Line 1a'));
    await settle();
    expect(mounted.reports[mounted.reports.length - 1]).toEqual({ writing: true, unsaved: true });

    await slow.release();

    expect(mounted.reports[mounted.reports.length - 1]).toEqual({ writing: false, unsaved: false });
  });

  it('counts an unanswered conflict and a paste box as unsaved, and a panel taken down as done', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();
    agentWrites(documents, { op: 'edit-line', lineId: 'l1', patch: { text: 'The agent wrote this.' } });
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'The person wrote this.');
    // The agent's edit is behind what the panel has read: the save will find it.
    blur(field('Line 1a'));
    await settle();
    expect(find(CONFLICT)).not.toBeNull();
    expect(mounted.reports[mounted.reports.length - 1]).toEqual({ writing: false, unsaved: true });

    const reports = mounted.reports;
    mounted.unmount();
    mounted = null;

    expect(reports[reports.length - 1]).toEqual({ writing: false, unsaved: false });
  });
});

describe('a choice about a conflict', () => {
  it('is asked again when the stored script moved on after it was shown', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();
    agentWrites(documents, { op: 'edit-line', lineId: 'l1', patch: { text: 'The agent wrote this.' } });
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'The person wrote this.');
    blur(field('Line 1a'));
    await settle();
    expect(words(find(CONFLICT))).toContain('Stored: The agent wrote this.');

    agentWrites(documents, { op: 'edit-line', lineId: 'l1', patch: { text: 'A third writer wrote this.' } });
    click(byText('button', 'Keep mine'));
    await settle();

    expect(words(find(CONFLICT))).toContain('Stored: A third writer wrote this.');
    expect((await storedScript(documents)).cards[0]!.lines[0]!.text).toBe('A third writer wrote this.');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
  });

  it('keeps what was typed after it was shown when theirs is chosen', async () => {
    const documents = fakeDocuments();
    seedScript(documents, sampleScript(), ID);
    mounted = mountPanel({ documents });
    await settle();
    agentWrites(documents, { op: 'edit-line', lineId: 'l1', patch: { text: 'The agent wrote this.' } });
    click(field('Line 1a'));
    typeInto(field('Line 1a'), 'The person wrote this.');
    blur(field('Line 1a'));
    await settle();

    // A second edit is made while the conflict is open, then theirs is chosen.
    click(field('Line 2a'));
    typeInto(field('Line 2a'), 'Typed after the conflict was shown.');
    blur(field('Line 2a'));
    click(byText('button', 'Use theirs'));
    await settle();

    // The choice was about the first draft, which has moved: the question stays open.
    expect(find(CONFLICT)).not.toBeNull();
    expect(words(SCRIPT_VIEW)).toContain('Typed after the conflict was shown.');
    expect(documents.updates.filter((update) => update.accepted)).toHaveLength(0);
  });
});
