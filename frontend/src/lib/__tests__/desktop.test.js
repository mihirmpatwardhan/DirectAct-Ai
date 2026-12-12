import { describe, expect, it } from 'vitest';
import { applyStepEvent, routeMeta, stepPhase, taskPhase } from '../taskModel.js';

const { handleEvent } = await import('../socket.js');
const { useApp } = await import('../../store/app.js');

describe('universal routing in the UI', () => {
  it('labels desktop and file steps, keeping the application and artifact', () => {
    expect(stepPhase('attach_file')).toBe('Attaching the file');
    expect(stepPhase('search_files')).toBe('Searching your folders');
    expect(stepPhase('something_new', 'desktop')).toBe('Working in the application');
    let steps = applyStepEvent([], { type: 'task_step_started', step_index: 3, command_type: 'attach_file', description: 'attach Test Report.pdf', environment: 'desktop', app: 'Practice Mail' });
    expect(taskPhase({ state: 'running', steps }).label).toBe('Attaching the file');
    steps = applyStepEvent(steps, { type: 'task_step_completed', step_index: 3, success: true, output_summary: 'attached', artifact: { kind: 'attachment', name: 'Test Report.pdf', verified: true } });
    expect(steps[3].app).toBe('Practice Mail');
    expect(steps[3].environment).toBe('desktop');
    expect(steps[3].artifact.name).toBe('Test Report.pdf');
    expect(routeMeta('hybrid').label).toBe('Hybrid');
    expect(routeMeta(undefined).label).toBe('Browser');
  });

  it('stores the route decision, desktop progress and emergency stop notice from server events', () => {
    const s = () => useApp.getState();
    handleEvent({ type: 'task_route', task_id: 'd1', route: 'hybrid', reason: 'hybrid route chosen', blocked: false,
      candidates: [{ route: 'hybrid', score: 1, available: true, why: 'UIA' }], subtasks: [{ environment: 'file', goal: 'find' }],
      understood_by: 'ai' }, 'sid2', s());
    expect(s().tasks.d1.route).toBe('hybrid');
    expect(s().tasks.d1.routing.candidates).toHaveLength(1);
    expect(taskPhase(s().tasks.d1).label).toBe('Choosing how to do it');
    handleEvent({ type: 'task_progress', task_id: 'd1', environment: 'desktop', app: 'Mail', window: 'New message',
      attachments: [{ name: 'a.pdf', verified: true }] }, 'sid2', s());
    expect(s().tasks.d1.app).toBe('Mail');
    expect(s().tasks.d1.route).toBe('hybrid');            // undefined fields never erase earlier ones
    handleEvent({ type: 'emergency_stop_result', stopped: ['d1'] }, 'sid2', s());
    expect(s().messages.sid2.at(-1).content).toMatch(/Emergency stop: 1 task/);
  });
});
