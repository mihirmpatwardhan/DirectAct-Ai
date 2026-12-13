import { describe, expect, it } from 'vitest';
import { applyStepEvent, canResume, interventionMeta, memoryStatus, taskPhase } from '../taskModel.js';

describe('taskModel', () => {
  it('derives the headline only from real state and steps', () => {
    expect(taskPhase({ state: 'running', steps: [] }).label).toBe('Understanding your request');
    const steps = applyStepEvent([], { type: 'task_step_started', step_index: 1, command_type: 'read_document', description: 'read document' });
    expect(taskPhase({ state: 'running', steps }).label).toBe('Reading the document');
    const done = applyStepEvent(steps, { type: 'task_step_completed', step_index: 1, success: true, output_summary: 'Read PDF' });
    expect(done[1].status).toBe('done');
    expect(taskPhase({ state: 'running', steps: done }).label).toBe('Deciding the next step');
    expect(taskPhase({ state: 'waiting_for_user' }).tone).toBe('wait');
    expect(taskPhase({ state: 'terminated' }).label).toMatch(/no reply/);
  });
  it('maps intervention kinds to what the user must do', () => {
    expect(interventionMeta('confirmation').group).toBe('confirm');
    expect(interventionMeta('captcha').group).toBe('captcha');
    expect(interventionMeta('two_factor').group).toBe('auth');
    expect(interventionMeta('element_not_found').group).toBe('stuck');
  });
  it('labels memory honestly and gates resume', () => {
    expect(memoryStatus({ status: 'completed', verified: false }).text).toBe('Completed · not verified');
    expect(canResume({ id: 'a', status: 'terminated' })).toBe(true);
    expect(canResume({ id: 'a', status: 'completed' })).toBe(false);
    expect(canResume({ id: 'a', status: 'running' }, new Set(['a']))).toBe(false);
  });
});

describe('pipeline (real subtask states only)', () => {
  it('marks stages from task_stage events, the rest pending, and never shows an unfinished stage as done', async () => {
    const { pipeline } = await import('../taskModel.js');
    const task = {
      state: 'running', routing: { subtasks: [{ goal: 'Find the PDF' }, { goal: 'Send it in WhatsApp' }] },
      stages: [{ index: 0, status: 'completed', goal: 'Find the PDF', finished_at: '2026-12-13T16:00:00Z' },
        { index: 1, status: 'running', goal: 'Send it in WhatsApp' }],
    };
    expect(pipeline(task).map((r) => r.label)).toEqual(['Completed', 'In progress']);
    expect(pipeline({ ...task, state: 'failed' })[1].label).toBe('Stopped');
    expect(pipeline({ ...task, stages: [] }).map((r) => r.label)).toEqual(['Pending', 'Pending']);
  });

  it('says whether a paused task waits for an approval or for an answer', async () => {
    const { taskPhase } = await import('../taskModel.js');
    expect(taskPhase({ state: 'waiting_for_user', waitingKind: 'confirmation' }).label).toBe('Awaiting your approval');
    expect(taskPhase({ state: 'waiting_for_user', waitingKind: 'clarification' }).label).toBe('Needs your answer');
  });
});
