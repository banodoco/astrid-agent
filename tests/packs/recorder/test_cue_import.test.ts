/**
 * Importing the prototype's cue files: cards of several lines, pickup overrides,
 * what did not come across, and the refusals.
 *
 * The example pair beside this file is in the prototype's own shape — sections of
 * stages, cue keys and ranges, points with their focus, a screen note and a
 * suggested length, beside a list of pickups that each replace one cue. The
 * importer is pure and reads values, so these tests hold it to what a person
 * gets: the cards and lines in the file's order, each line labelled with its cue
 * key, every pickup on the line its cue names, and one row for each thing that
 * has no place in the new format. The files it is given come out unchanged.
 *
 * The edits it returns go onto an empty script through the pack's own
 * `applyEdit`, so what an import would save is the script `scriptProblems`
 * accepts and the declared schema checks — nothing else.
 */
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { createDocumentSchemaChecker } from '@astrid/editor-sdk';
import {
  CUE_IMPORT_LIMITS,
  parseCueFiles,
  type CueDrop,
  type CueImport,
} from '../../../astrid/packs/recorder/ui/recorder/cueImport';
import {
  applyEdit,
  emptyScript,
  scriptProblems,
  type Script,
  type ScriptCard,
  type ScriptRef,
} from '../../../astrid/packs/recorder/ui/recorder/script';

const SUBJECT: ScriptRef = { kind: 'project', id: 'project-1' };

function json(name: string): unknown {
  return JSON.parse(readFileSync(new URL(name, import.meta.url), 'utf8'));
}

/** The example pair, read fresh: a test that changes one is not seen by the next. */
function example(): { cues: unknown; pickups: unknown } {
  return { cues: json('./cue-import/example-cues.json'), pickups: json('./cue-import/example-pickups.json') };
}

function imported(cues: unknown, pickups: unknown = []): CueImport {
  const result = parseCueFiles(cues, pickups);
  if (result.status === 'refused') throw new Error(`refused: ${result.problems.join('; ')}`);
  return result;
}

function refused(cues: unknown, pickups: unknown = []): readonly string[] {
  const result = parseCueFiles(cues, pickups);
  if (result.status !== 'refused') throw new Error('the import should have been refused');
  return result.problems;
}

/** The edits, on an empty script, in the order the importer gave them. */
function applied(result: CueImport): Script {
  return result.edits.reduce(
    (script, edit) => applyEdit(script, edit),
    emptyScript(SUBJECT, { title: result.title }),
  );
}

/** The line a cue key labels, wherever it sits. */
function lineAt(script: Script, label: string) {
  for (const card of script.cards) {
    const line = card.lines.find((candidate) => candidate.label === label);
    if (line) return line;
  }
  throw new Error(`no line is labelled ${label}`);
}

function row(dropped: readonly CueDrop[], path: string): CueDrop {
  const found = dropped.find((entry) => entry.path === path);
  if (!found) throw new Error(`nothing was dropped at ${path}`);
  return found;
}

/** The example cue document with one stage changed. */
function cuesWithStage(index: number, patch: Record<string, unknown>): Record<string, unknown> {
  const cues = example().cues as Record<string, unknown>;
  const sections = cues.sections as Record<string, unknown>[];
  const stages = sections[0]!.stages as Record<string, unknown>[];
  stages[index] = { ...stages[index]!, ...patch };
  return cues;
}

function cuesWithPickup(patch: Record<string, unknown>): unknown {
  const pickups = example().pickups as Record<string, unknown>[];
  return [{ ...pickups[0]!, ...patch }];
}

/** The example's pickups, with the last one sent to a cue no card carries. */
function pickupsWithOneMissingCue(): unknown {
  const pickups = example().pickups as Record<string, unknown>[];
  return [...pickups.slice(0, -1), { ...pickups[pickups.length - 1]!, cue: 'B9' }];
}

describe('the example cue files', () => {
  it('become one card per stage, in the file order, with the cue key as each line label', () => {
    const result = imported(example().cues, example().pickups);

    expect(result.title).toBe('Window-box workshop');
    expect(result.edits.map((edit) => edit.op)).toEqual([
      'insert-card',
      'insert-card',
      'insert-card',
      'insert-card',
      'insert-pickup',
      'insert-pickup',
      'insert-pickup',
    ]);

    const script = applied(result);
    expect(script.title).toBe('Window-box workshop');
    expect(scriptProblems(script)).toEqual([]);
    expect(
      script.cards.map((card) => ({
        label: card.label,
        title: card.title,
        lines: card.lines.map((line) => [line.label, line.text]),
      })),
    ).toEqual([
      {
        label: 'B1–B3',
        title: 'The empty box',
        lines: [
          ['B1', 'The box arrived folded flat, in one piece of card.'],
          ['B2', 'Nothing was missing.'],
          ['B3', 'The tape was the only waste.'],
        ],
      },
      {
        label: 'B4',
        title: 'One fold',
        lines: [['B4', 'Fold once, along the printed line, and press it down.']],
      },
      {
        label: 'B5–B6',
        title: 'Filling the box',
        lines: [
          ['B5', 'Fill it two thirds with soil.'],
          ['B6', 'Then set the plants in one at a time.'],
        ],
      },
      {
        label: 'B7',
        title: 'Where it goes',
        lines: [['B7', 'And then it goes on the sill, facing the light.']],
      },
    ]);
  });

  it('keeps the points, their emphasis, the direction, the screen note and the seconds', () => {
    const script = applied(imported(example().cues, example().pickups));

    expect(script.cards[0]!.points.map((point) => [point.text, point.emphasis])).toEqual([
      ['It arrived folded flat.', 'folded flat'],
      ['Nothing was missing.', 'Nothing was missing'],
      ['The tape was the only waste.', 'only waste'],
    ]);
    expect(script.cards[0]!.direction).toBe('Look at the box, not the camera.');
    expect(script.cards[0]!.visual).toEqual({
      note: 'Wide shot of the box on the bench',
      media: null,
      from: null,
      to: null,
    });
    expect(script.cards[0]!.target_seconds).toBe(9.25);

    // A stage that names no emphasis has points with none, and one that names
    // none at all is kept as it is too.
    expect(script.cards[2]!.points.map((point) => point.emphasis)).toEqual([null]);
    expect(script.cards[2]!.target_seconds).toBe(12.5);
    expect(script.cards[3]!.target_seconds).toBe(4);
    expect(script.cards[3]!.visual?.note).toBe('The window, from the bench');
  });

  it('puts each pickup on the line its cue labels, with its own words and details', () => {
    const script = applied(imported(example().cues, example().pickups));

    expect(
      script.pickups.map((pickup) => ({
        title: pickup.title,
        line: pickup.line_id,
        text: pickup.text_override,
        points: pickup.points?.map((point) => [point.text, point.emphasis]) ?? null,
        direction: pickup.direction,
        seconds: pickup.target_seconds,
        status: pickup.status,
      })),
    ).toEqual([
      {
        title: 'Softer read',
        line: lineAt(script, 'B2').id,
        text: 'Nothing at all was missing.',
        points: [['Nothing was missing.', 'Nothing']],
        direction: 'Half the volume, same pace.',
        seconds: 5,
        status: 'open',
      },
      {
        title: 'Faster fill',
        line: lineAt(script, 'B5').id,
        text: 'Fill it halfway with soil, then set the plants.',
        points: [['Soil first, plants second.', 'Soil first']],
        direction: 'Straight through, no pause.',
        seconds: 4.5,
        status: 'recorded',
      },
      {
        title: 'Same words, slower',
        line: lineAt(script, 'B7').id,
        text: 'And then it goes on the sill, facing the light.',
        points: [['Point at the window.', 'window']],
        direction: 'Turn to the window as you say it.',
        seconds: 6,
        status: 'open',
      },
    ]);
  });

  it('lists everything it did not carry over, grouped by place', () => {
    const { dropped } = imported(example().cues, example().pickups);

    expect(row(dropped, 'revision')).toMatchObject({ kind: 'unknown', count: 1 });
    expect(row(dropped, 'cuts')).toMatchObject({ kind: 'cuts', count: 2 });
    expect(row(dropped, 'order')).toMatchObject({ kind: 'order', count: 1 });
    expect(row(dropped, 'sections[].name')).toMatchObject({ kind: 'section', count: 2 });
    expect(row(dropped, 'sections[].after')).toMatchObject({ kind: 'section', count: 2 });
    expect(row(dropped, 'sections[].stages[].heading')).toMatchObject({ kind: 'stage', count: 4 });
    expect(row(dropped, 'sections[].stages[].leadIn')).toMatchObject({ kind: 'stage', count: 4 });
    expect(row(dropped, 'sections[].stages[].part')).toMatchObject({ kind: 'stage', count: 4 });
    expect(row(dropped, 'sections[].stages[].detail')).toMatchObject({ kind: 'unknown', count: 1 });
    expect(row(dropped, 'pickups[].id')).toMatchObject({ kind: 'pickup', count: 3 });
    expect(row(dropped, 'pickups[].cuts')).toMatchObject({ kind: 'cuts', count: 3 });
    expect(row(dropped, 'pickups[].phrase')).toMatchObject({ kind: 'pickup', count: 1 });

    // Every row says why, and the same place and reason is one row, not many.
    expect(dropped.every((entry) => entry.reason.length > 0 && entry.count >= 1)).toBe(true);
    expect(new Set(dropped.map((entry) => `${entry.kind}\u0000${entry.path}`)).size).toBe(dropped.length);
  });

  it('leaves the files it was given exactly as they were', () => {
    const { cues, pickups } = example();
    const before = JSON.stringify([cues, pickups]);

    parseCueFiles(cues, pickups);

    expect(JSON.stringify([cues, pickups])).toBe(before);
    expect(cues).toEqual(JSON.parse(before)[0]);
  });

  it('mints new ids, never one the file already uses', () => {
    const script = applied(imported(example().cues, example().pickups));
    const ids = [
      ...script.cards.map((card) => card.id),
      ...script.cards.flatMap((card) => card.lines.map((line) => line.id)),
      ...script.cards.flatMap((card) => card.points.map((point) => point.id)),
      ...script.pickups.map((pickup) => pickup.id),
    ];

    expect(new Set(ids).size).toBe(ids.length);
    expect(ids.every((id) => /^(card|line|point|pickup)-[a-z0-9]+$/.test(id))).toBe(true);
    expect(ids.some((id) => /B[1-7]|Q00[1-3]|opening|bench/.test(id))).toBe(false);
  });
});

describe('the script an import would save', () => {
  it('is the script the pack\'s own rules and the declared schema accept', () => {
    const script = applied(imported(example().cues, example().pickups));
    const schema = json('../../../astrid/packs/recorder/schemas/script.v1.json');
    const check = createDocumentSchemaChecker(schema);

    expect(scriptProblems(script)).toEqual([]);
    expect(check.check(script)).toEqual([]);
    expect(check.accepts(script)).toBe(true);
  });
});

describe('a file the importer will not read', () => {
  it('refuses a line over the schema\'s limit, naming the place', () => {
    const long = 'x'.repeat(CUE_IMPORT_LIMITS.lineChars + 1);
    const problems = refused(cuesWithStage(0, { script: { B1: long, B2: 'Nothing was missing.', B3: 'The tape.' } }));

    expect(problems.join('\n')).toContain(`sections[0].stages[0].script.B1 is ${long.length} characters`);
  });

  it('refuses a cue range that names more cues than a card holds', () => {
    const problems = refused(cuesWithStage(1, { cues: 'B1–B300', script: { B1: 'One.' } }));

    expect(problems.join('\n')).toContain('sections[0].stages[1].cues "B1–B300" names 300 cues');
  });

  it('refuses a script map that does not give one line per cue', () => {
    const missing = refused(cuesWithStage(0, { script: { B1: 'The box arrived folded flat.', B2: 'Nothing was missing.' } }));
    expect(missing.join('\n')).toContain('sections[0].stages[0].script gives no line for B3');

    const extra = refused(cuesWithStage(1, { script: { B4: 'Fold once.', B5: 'And again.' } }));
    expect(extra.join('\n')).toContain('sections[0].stages[1].script gives a line for B5');
  });

  it('refuses a cue range that ends before it starts, and a cue key that is not one', () => {
    expect(refused(cuesWithStage(1, { cues: 'B4–B1' })).join('\n')).toContain('ends before it starts');
    expect(refused(cuesWithStage(1, { cues: '4B' })).join('\n')).toContain(
      'sections[0].stages[1].cues "4B" is not cue keys of one letter, in order',
    );
  });

  it('refuses emphasis that does not line up with its points', () => {
    expect(refused(cuesWithStage(0, { focus: ['folded flat', 'Nothing was missing'] })).join('\n')).toContain(
      'sections[0].stages[0].focus stresses 2 points and points holds 3',
    );
    expect(refused(cuesWithStage(0, { focus: ['folded flat', 'nothing', 'waste'] })).join('\n')).toContain(
      'sections[0].stages[0].focus[1] "nothing" is not part of points[1]',
    );
  });

  it('refuses a document that is not a cue document at all', () => {
    expect(refused([])).toEqual([
      'the cue document must be an object with the project name, its sections and their stages',
    ]);
    expect(refused({ sections: [] }).join('\n')).toContain('project must name the recording, as text');
    expect(refused({ project: 'Window-box workshop' }).join('\n')).toContain(
      'sections must be a list of at least one section',
    );
    expect(refused({ project: 'Window-box workshop', sections: [{}] }).join('\n')).toContain(
      'sections[0].stages must be a list of at least one stage',
    );
    expect(refused({ project: 'Window-box workshop', sections: [{ stages: [] }] }).join('\n')).toContain(
      'sections[0].stages must be a list of at least one stage',
    );
  });

  it('refuses a seconds field the schema cannot hold, and keeps a fraction as it is', () => {
    expect(refused(cuesWithStage(0, { seconds: 0 })).join('\n')).toContain(
      'sections[0].stages[0].seconds must be a number of seconds above 0',
    );
    expect(refused(cuesWithStage(0, { seconds: '9' })).join('\n')).toContain(
      'sections[0].stages[0].seconds must be a number of seconds',
    );
    expect(refused(cuesWithStage(0, { seconds: 36001 })).join('\n')).toContain(
      'sections[0].stages[0].seconds must be a number of seconds above 0 and at most 36000',
    );

    const script = applied(imported(cuesWithStage(0, { seconds: 10.317 }), []));
    expect(script.cards[0]!.target_seconds).toBe(10.317);
  });

  it('refuses a pickup status or a replacement it cannot place', () => {
    expect(refused(example().cues, cuesWithPickup({ status: 'closed' })).join('\n')).toContain(
      'pickups[0].status "closed" is not a pickup status',
    );
    expect(refused(example().cues, cuesWithPickup({ script: { B3: 'Not this cue.' } })).join('\n')).toContain(
      'pickups[0].script gives words for B3, not for cue B2 alone',
    );
  });
});

describe('a pickup whose cue is not in the document', () => {
  it('is left out, with the reason, and the rest of the import stands', () => {
    const result = imported(example().cues, pickupsWithOneMissingCue());

    expect(result.edits.map((edit) => edit.op)).toEqual([
      'insert-card',
      'insert-card',
      'insert-card',
      'insert-card',
      'insert-pickup',
      'insert-pickup',
    ]);
    expect(row(result.dropped, 'pickups[].cue')).toMatchObject({
      kind: 'pickup',
      count: 1,
      reason: 'cue B9 is not in this cue document, so this pickup is left out',
    });

    const script = applied(result);
    expect(script.pickups.map((pickup) => pickup.title)).toEqual(['Softer read', 'Faster fill']);
    expect(scriptProblems(script)).toEqual([]);
  });

  it('is left out rather than guessed at when no cards carry lines at all', () => {
    const cues = example().cues as Record<string, unknown>;
    const sections = (cues.sections as Record<string, unknown>[]).map((section) => ({
      ...section,
      stages: (section.stages as Record<string, unknown>[]).map((stage) => {
        const { script, ...rest } = stage;
        return rest;
      }),
    }));
    const result = imported({ ...cues, sections }, example().pickups);

    expect(result.edits.every((edit) => edit.op === 'insert-card')).toBe(true);
    expect(result.dropped.filter((entry) => entry.path === 'pickups[].cue')).toHaveLength(3);
  });
});

describe('a stage', () => {
  it('becomes a card with no lines when it has no script yet, keeping the rest', () => {
    const cues = example().cues as Record<string, unknown>;
    const sections = cues.sections as Record<string, unknown>[];
    const stages = sections[0]!.stages as Record<string, unknown>[];
    stages[1] = Object.fromEntries(Object.entries(stages[1]!).filter(([key]) => key !== 'script'));

    const script = applied(imported(cues, []));

    expect(script.cards[1]!.label).toBe('B4');
    expect(script.cards[1]!.lines).toEqual([]);
    expect(script.cards[1]!.points).toHaveLength(1);
    expect(script.cards[1]!.direction).toBe('Let the fold land before you speak.');
    expect(scriptProblems(script)).toEqual([]);
  });

  it('keeps a card with no visual as no visual', () => {
    const script = applied(imported(cuesWithStage(1, { screen: '' }), []));

    expect(script.cards[1]!.visual).toBeNull();
  });
});

describe('the same cue key given a line twice', () => {
  it('is refused, because a pickup would not know which line it replaces', () => {
    const cues = example().cues as Record<string, unknown>;
    const sections = cues.sections as Record<string, unknown>[];
    const stages = sections[0]!.stages as Record<string, unknown>[];
    stages[1] = { ...stages[1]!, cues: 'B1', script: { B1: 'Fold once, along the printed line.' } };

    expect(refused(cues, []).join('\n')).toContain('cue B1 is given a line by two stages');
  });
});

describe('a card of many lines', () => {
  it('is one card, with one line per cue key, in the order the keys run', () => {
    const cues = example().cues as Record<string, unknown>;
    const sections = cues.sections as Record<string, unknown>[];
    const keys = Array.from({ length: 12 }, (_, index) => `B${index + 1}`);
    const stage = {
      ...(sections[0]!.stages as Record<string, unknown>[])[0]!,
      cues: 'B1–B12',
      script: Object.fromEntries(keys.map((key) => [key, `Line ${key}.`])),
    };

    const script = applied(imported({ ...cues, sections: [{ ...sections[0]!, stages: [stage] }] }, []));
    const card: ScriptCard | undefined = script.cards[0];

    expect(script.cards).toHaveLength(1);
    expect(card?.label).toBe('B1–B12');
    expect(card?.lines.map((line) => line.label)).toEqual(keys);
    expect(card?.lines.map((line) => line.text)).toEqual(keys.map((key) => `Line ${key}.`));
  });
});
