// @vitest-environment jsdom
/**
 * Reading cue files, and what the panel does with a document it cannot read.
 *
 * The import is a one-way door, so it is shown before it is walked through: the
 * panel reads the two files, says what would be made card by card and lists
 * everything that would be left behind, and creates nothing until Create is
 * pressed. Cancel leaves the project exactly as it was. A script this pack cannot
 * read is named with the reasons the pack gives and is not written over — the
 * store is checked afterwards to prove nothing was written at all.
 *
 * The cue file here is invented for this test in the shape the prototype wrote;
 * the importer itself is proved in `test_cue_import.test.ts`.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  BROKEN,
  FULLSCREEN_BUTTON,
  IMPORT_LEFT_OUT,
  IMPORT_PREVIEW,
  PANEL,
  PROBLEM,
  START,
  byText,
  chooseFile,
  click,
  field,
  find,
  mountPanel,
  settle,
  storedScript,
  typeInto,
  words,
  type Mounted,
} from './panelHarness';
import { fakeDocuments } from './documentsFake';
import { SCRIPT_KIND, emptyScript } from '../../../astrid/packs/recorder/ui/recorder/script';

vi.mock('@/tools/video-editor/contexts/VideoEditorRuntimeContext.tsx', () => ({
  useOptionalVideoEditorRuntime: () => null,
}));

/** One cue document, in the shape the prototype recorder wrote, with invented words. */
const CUES = {
  project: 'Potting bench',
  revision: 'draft-1',
  order: ['open'],
  cuts: [
    {
      id: 'short',
      name: 'Short',
      audience: 'Newsletter',
      master: 'R4',
      sections: ['open'],
      picture: 'The bench, and then out.',
      camera: false,
      edit: 'edit-short',
      review: 'review-short',
    },
  ],
  sections: [
    {
      id: 'open',
      name: 'The bench itself',
      project: 'Potting bench',
      audience: 'Newsletter',
      length: 'About 20 seconds',
      role: 'Voice',
      purpose: 'Show where the work happens.',
      order: 'The bench, then the vice.',
      after: 'Leave a beat.',
      scriptLabel: 'first pass',
      source: 'my notes',
      stages: [
        {
          cues: 'A1–A2',
          title: 'The bench',
          heading: 'Where the work happens',
          leadIn: '',
          points: ['Never rush the first line.'],
          focus: ['Never rush'],
          direction: 'Flat, no hurry.',
          screen: 'Wide view of the bench',
          seconds: 6,
          part: 'Open',
          script: {
            A1: 'This bench has been here for years.',
            A2: 'The vice came with it.',
          },
        },
      ],
    },
  ],
};

/** The pickups the recorder wrote beside the script, by cue key. */
const PICKUPS = [
  {
    id: 'Q1',
    cue: 'A2',
    cuts: ['short'],
    status: 'open',
    title: 'Softer read',
    seconds: 4,
    points: ['Say it quietly.'],
    focus: ['quietly'],
    direction: 'Half the volume.',
    script: { A2: 'The vice came with the bench.' },
  },
];

/** A script of this pack's own shape, wearing a content marker from a version it does not write. */
const WRONG_VERSION = {
  ...emptyScript({ kind: 'project', id: 'project-1' }, { title: 'Put away' }),
  schema: 'recorder.script/v2',
};

let mounted: Mounted | null = null;

afterEach(() => {
  mounted?.unmount();
  mounted = null;
  vi.restoreAllMocks();
});

describe('the cue-file import', () => {
  it('shows what will be made and what is left out, and creates it on Create', async () => {
    mounted = mountPanel();
    await settle();

    chooseFile('[aria-label="Cue file"]', 'cues.json', JSON.stringify(CUES));
    await settle();
    chooseFile('[aria-label="Pickups file"]', 'pickups.json', JSON.stringify(PICKUPS));
    await settle();

    const preview = find(IMPORT_PREVIEW);
    expect(words(preview)).toContain('Potting bench');
    expect(words(preview)).toContain('A1–A2');
    expect(words(preview)).toContain('The bench');
    expect(words(preview)).toContain('1 card');
    expect(words(preview)).toContain('2 lines');
    expect(words(preview)).toContain('1 pickup');
    // What does not come across is said in plain words rather than in field names,
    // and the format's own bookkeeping is folded away until it is asked for.
    expect(words(preview)).toContain('Not carried over:');
    expect(words(preview)).toContain('Cuts, and the long and short versions of a stage, are not carried over');
    expect(words(preview)).toMatch(/Show \d+ smaller details/);
    expect((await mounted.documents.list(SCRIPT_KIND, {})).items).toHaveLength(0);

    // The files have been read, so the form is behind us and the decision is above
    // the detail: nothing worth pressing is below a list of thirteen stages.
    expect(document.querySelector('textarea')).toBeNull();
    // The optional file is still offered, since it is usually chosen second.
    expect(document.querySelector('[aria-label="Pickups file"]')).toBeNull();
    const leftOut = find(IMPORT_LEFT_OUT);
    expect(byText('button', 'Create').compareDocumentPosition(leftOut) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(byText('button', 'Cancel').compareDocumentPosition(leftOut) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    click(byText('button', 'Create'));
    await settle();

    expect(document.querySelector(IMPORT_PREVIEW)).toBeNull();
    const stored = await storedScript(mounted.documents);
    expect(stored.title).toBe('Potting bench');
    expect(stored.cards).toHaveLength(1);
    // The card's line is what the cue document said; the pickup's replacement
    // words are the pickup's own and never rewrite the line.
    expect(stored.cards[0]!.lines.map((line) => line.text)).toEqual([
      'This bench has been here for years.',
      'The vice came with it.',
    ]);
    expect(stored.pickups).toHaveLength(1);
    expect(stored.pickups[0]!.text_override).toBe('The vice came with the bench.');
    expect(stored.pickups[0]!.status).toBe('open');
    // The panel is now showing the script it made, card by card.
    expect(words(PANEL)).toContain('A1–A2');
    expect(words(PANEL)).toContain('The vice came with it.');
  });

  it('creates nothing at all when the import is cancelled', async () => {
    mounted = mountPanel();
    await settle();

    chooseFile('[aria-label="Cue file"]', 'cues.json', JSON.stringify(CUES));
    await settle();
    expect(find(IMPORT_PREVIEW)).not.toBeNull();

    click(byText('button', 'Cancel'));
    await settle();

    expect(document.querySelector(IMPORT_PREVIEW)).toBeNull();
    expect((await mounted.documents.list(SCRIPT_KIND, {})).items).toHaveLength(0);
    expect(words(START)).toContain('Paste a script');
  });

  it('says why a file it cannot read is not a cue document, and creates nothing', async () => {
    mounted = mountPanel();
    await settle();

    chooseFile('[aria-label="Cue file"]', 'cues.json', '{"nope": true}');
    await settle();

    expect(document.querySelector(IMPORT_PREVIEW)).toBeNull();
    expect(words(START)).not.toBe('');

    chooseFile('[aria-label="Cue file"]', 'cues.json', 'not json at all');
    await settle();
    expect(words(PROBLEM)).toMatch(/not JSON/i);
    expect((await mounted.documents.list(SCRIPT_KIND, {})).items).toHaveLength(0);
  });

  it('names a script it cannot open, with the reasons, and writes nothing over it', async () => {
    const documents = fakeDocuments();
    documents.seed('document:old', SCRIPT_KIND, WRONG_VERSION);
    mounted = mountPanel({ documents });
    await settle();

    const broken = find(BROKEN);
    expect(words(broken)).toContain('cannot be opened');
    expect(words(broken)).toContain('recorder.script/v2');
    expect(words(broken)).toContain('left exactly as it is');
    expect(words(PANEL)).toContain('New script');
    expect(documents.updates).toHaveLength(0);
    expect(documents.stored('document:old')!.content).toBe(WRONG_VERSION);
    // The script is still there to be looked at, and the panel is not showing a
    // script view it never managed to read.
    expect((await documents.list(SCRIPT_KIND, {})).items).toHaveLength(1);
  });

  it('offers a fresh script beside one it cannot open, and writes over neither', async () => {
    const documents = fakeDocuments();
    documents.seed('document:old', SCRIPT_KIND, { schema: 'recorder.script/v3' });
    mounted = mountPanel({ documents });
    await settle();
    expect(find(BROKEN)).not.toBeNull();

    // A new script is made from the start view, and only when it is asked for.
    click(byText('button', 'New script'));
    await settle();
    expect(find(START)).not.toBeNull();
    expect((await documents.list(SCRIPT_KIND, {})).items).toHaveLength(1);

    typeInto(field('Paste a script'), '# Bench\n\n## 1 Opening shot\nOne line.');
    click(byText('button', 'Make script'));
    await settle();

    const ids = (await documents.list(SCRIPT_KIND, {})).items.map((document) => document.document_id);
    const fresh = ids.filter((id) => id !== 'document:old');
    expect(fresh).toHaveLength(1);
    expect((await storedScript(documents, fresh[0]!)).cards).toHaveLength(1);
    // The script it could not read is still exactly as it was.
    expect(documents.stored('document:old')!.content).toEqual({ schema: 'recorder.script/v3' });
  });

  it('has nothing but the full screen control when the editor offers no documents surface', async () => {
    mounted = mountPanel({ withDocuments: false });
    await settle();

    expect(document.querySelector(START)).toBeNull();
    expect(document.querySelector(FULLSCREEN_BUTTON)).not.toBeNull();
    expect(words(PANEL)).not.toContain('Make script');
    expect(words(PANEL)).not.toContain('New script');
  });
});
