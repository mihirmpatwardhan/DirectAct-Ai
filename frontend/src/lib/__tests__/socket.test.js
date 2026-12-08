import { describe, expect, it } from 'vitest';

const { handleEvent } = await import('../socket.js');
const { useApp } = await import('../../store/app.js');

describe('socket event handling', () => {
  it('builds tasks, steps, interventions and messages only from server events', () => {
    const s = () => useApp.getState();
    handleEvent({ type: 'task_state_changed', task_id: 't1', state: 'running', instruction: 'find shoes' }, 'sid', s());
    handleEvent({ type: 'task_step_started', task_id: 't1', step_index: 1, command_type: 'navigate', description: 'open shop.test' }, 'sid', s());
    handleEvent({ type: 'task_step_completed', task_id: 't1', step_index: 1, command_type: 'navigate', success: true, output_summary: 'Opened' }, 'sid', s());
    expect(s().tasks.t1.steps[1].status).toBe('done');
    handleEvent({ type: 'task_plan', task_id: 't1', goal: 'Buy shoes', steps: ['search', 'compare'], prepared_content: { note: 'hi' }, needs_approval: ['pay'] }, 'sid', s());
    expect(s().tasks.t1.plan.steps).toEqual(['search', 'compare']);
    expect(s().tasks.t1.plan.prepared.note).toBe('hi');
    expect(s().tasks.t1.steps[1].status).toBe('done');
    handleEvent({ type: 'intervention_requested', task_id: 't1', intervention_id: 'i1', kind: 'confirmation', title: 'Confirm', message: 'ok?', options: ['Approve', 'Deny'], allow_free_text: false, timeout_seconds: 120, created_at: 'x', deadline_at: 'y' }, 'sid', s());
    expect(s().interventions.i1.session_id).toBe('sid');
    handleEvent({ type: 'task_state_changed', task_id: 't1', state: 'cancelled', reason: 'Declined' }, 'sid', s());
    expect(s().interventions.i1).toBeUndefined();
    handleEvent({ type: 'text_chunk', message_id: 'm1', content: 'Hel' }, 'sid', s());
    handleEvent({ type: 'text_chunk', message_id: 'm1', content: 'lo' }, 'sid', s());
    handleEvent({ type: 'stream_end', message_id: 'm1' }, 'sid', s());
    expect(s().messages.sid.at(-1).content).toBe('Hello');
    handleEvent({ type: 'text_chunk', message_id: 'm1', content: 'dup' }, 'sid', s());
    expect(s().messages.sid.at(-1).content).toBe('Hello');
    handleEvent({ type: 'intervention_resolved', intervention_id: 'i9', outcome: 'timed_out', message: 'Task paused because no user response was received within 120 seconds.' }, 'sid', s());
    expect(s().messages.sid.at(-1).content).toMatch(/within 120 seconds/);
  });
});
