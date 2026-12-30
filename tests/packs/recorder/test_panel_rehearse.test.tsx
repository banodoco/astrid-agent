// @vitest-environment jsdom
/**
 * The Rehearse view, through the panel the host mounts.
 *
 * Rehearsal is a keyboard: one card at a time, its position, Previous and Next,
 * and an elapsed timer measured against the card's own target. These tests hold
 * it to what a reader gets — the card's line, points and direction on their own,
 * the keys moving through the script and stopping at each end, the keys doing
 * nothing while the keyboard is anywhere else or in a field, a run of the open
 * pickups showing each pickup's own words, and the timer ticking only while the
 * panel is really on screen.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ELAPSED,
  POSITION,
  REHEARSE,
  SCRIPT_VIEW,
  advance,
  byText,
  choose,
  click,
  field,
  find,
  focus,
  mountPanel,
  press,
  seedScript,
  settle,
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
  vi.useRealTimers();
});

/** The sample script with two open pickups and one already read. */
function withPickups() {
  return edited(
    sampleScript(),
    {
      op: 'insert-pickup',
      at: 0,
      pickup: {
        id: 'pu1',
        line_id: 'l2',
        title: 'Softer read',
        text_override: 'The vice came with the bench, years ago.',
        points: null,
        direction: null,
        target_seconds: null,
        status: 'open',
      },
    },
    {
      op: 'insert-pickup',
      at: 1,
      pickup: {
        id: 'pu2',
        line_id: 'l1',
        title: 'Quieter',
        text_override: null,
        points: null,
        direction: null,
        target_seconds: 6,
        status: 'open',
      },
    },
    {
      op: 'insert-pickup',
      at: 2,
      pickup: {
        id: 'pu3',
        line_id: 'l3',
        title: 'Already read',
        text_override: null,
        points: null,
        direction: null,
        target_seconds: null,
        status: 'recorded',
      },
    },
  );
}

async function openRehearsal(script = sampleScript()): Promise<Mounted> {
  const documents = fakeDocuments();
  seedScript(documents, script);
  const panel = mountPanel({ documents });
  await settle();
  click(byText('button', 'Rehearse'));
  return panel;
}

describe('the rehearse view', () => {
  it('reads one card at a time, with its position, its points and its direction', async () => {
    mounted = await openRehearsal();

    const first = words(find(REHEARSE));
    expect(first).toContain('The bench');
    expect(first).toContain('This bench has been here for years.');
    expect(first).toContain('The vice came with it.');
    expect(first).toContain('Land the word years.');
    expect(first).toContain('Steady, no hurry.');
    expect(first).not.toContain('It opens wider than it looks.');
    expect(words(find(POSITION))).toBe('1 of 2');

    click(byText('button', 'Next'));

    const second = words(find(REHEARSE));
    expect(second).toContain('It opens wider than it looks.');
    expect(second).not.toContain('Steady, no hurry.');
    expect(words(find(POSITION))).toBe('2 of 2');

    click(byText('button', 'Previous'));
    expect(words(find(POSITION))).toBe('1 of 2');
  });

  it('moves with the arrow keys and Space, and stops at each end', async () => {
    mounted = await openRehearsal();
    focus(REHEARSE);

    press('ArrowRight');
    expect(words(find(POSITION))).toBe('2 of 2');
    press('ArrowRight');
    expect(words(find(POSITION))).toBe('2 of 2');
    press(' ');
    expect(words(find(POSITION))).toBe('2 of 2');
    press('ArrowLeft');
    expect(words(find(POSITION))).toBe('1 of 2');
    press('ArrowLeft');
    expect(words(find(POSITION))).toBe('1 of 2');
    press(' ');
    expect(words(find(POSITION))).toBe('2 of 2');
  });

  it('ignores the keys while the keyboard is elsewhere, or in a field', async () => {
    mounted = await openRehearsal();

    // A button in the panel's own header: the rehearsal must not move, and
    // Space must not also start something.
    focus(byText('button', 'New script'));
    press('ArrowRight');
    press(' ');
    expect(words(find(POSITION))).toBe('1 of 2');
    expect((await mounted.documents.list('recorder.script', {})).items).toHaveLength(1);

    // The field inside the rehearsal itself: the arrows belong to the field.
    focus(field('Run'));
    press('ArrowRight');
    press(' ');
    expect(words(find(POSITION))).toBe('1 of 2');

    // ...and the area itself still works.
    focus(REHEARSE);
    press('ArrowRight');
    expect(words(find(POSITION))).toBe('2 of 2');
  });

  it('runs only the open pickups, showing the words each one reads', async () => {
    mounted = await openRehearsal(withPickups());

    choose(field('Run'), 'Open pickups (2)');

    // The pickups come in the order their lines are read: the first, then the
    // line the second one replaces, which is what that pickup asks for.
    const first = words(find(REHEARSE));
    expect(words(find(POSITION))).toBe('1 of 2');
    expect(first).toContain('This bench has been here for years.');
    expect(first).toContain('the card’s words');
    expect(first).toContain('Card 1 — The bench');

    focus(REHEARSE);
    press('ArrowRight');

    const second = words(find(REHEARSE));
    expect(second).toContain('The vice came with the bench, years ago.');
    expect(second).toContain('your own words');
    expect(second).not.toContain('Already read');

    choose(field('Run'), 'The whole script');
    expect(words(find(POSITION))).toBe('1 of 2');
    expect(words(find(REHEARSE))).toContain('Steady, no hurry.');
  });

  it('times the read against the card’s target, and stops while the panel is hidden', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    mounted = await openRehearsal();

    expect(words(find(ELAPSED))).toBe('0:00 of 0:08');

    advance(2000);
    expect(words(find(ELAPSED))).toBe('0:02 of 0:08');

    // Hidden is not the same as read: the panel keeps what it has, and stops.
    mounted.show(false);
    advance(5000);
    expect(words(find(ELAPSED))).toBe('0:00 of 0:08');

    mounted.show(true);
    advance(3000);
    expect(words(find(ELAPSED))).toBe('0:03 of 0:08');

    // The next card has its own target, and its own clock.
    click(byText('button', 'Next'));
    expect(words(find(ELAPSED))).toBe('0:00 of 0:05');
  });

  it('runs the whole script and says so when there is nothing to rehearse', async () => {
    mounted = await openRehearsal(edited(sampleScript(), { op: 'delete-card', cardId: 'c1' }, { op: 'delete-card', cardId: 'c2' }));
    expect(words(find(REHEARSE))).toMatch(/nothing to rehearse yet/i);

    choose(field('Run'), 'Open pickups (0)');
    expect(words(find(REHEARSE))).toMatch(/no open pickups/i);
    expect(document.querySelector(SCRIPT_VIEW)).toBeNull();
  });

  it('takes the keyboard as it opens, restarts its clock, and keeps the card across views', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    const documents = fakeDocuments();
    seedScript(documents, sampleScript());
    mounted = mountPanel({ documents });
    await settle();

    click(byText('button', 'Rehearse'));

    // No click into the rehearsal first: the keys work as soon as it opens.
    press('ArrowRight');
    expect(words(find(POSITION))).toBe('2 of 2');

    advance(2000);
    expect(words(find(ELAPSED))).toBe('0:02 of 0:05');
    click(byText('button', 'Restart'));
    expect(words(find(ELAPSED))).toBe('0:00 of 0:05');

    click(byText('button', 'Script'));
    click(byText('button', 'Rehearse'));
    expect(words(find(POSITION))).toBe('2 of 2');
  });
});
