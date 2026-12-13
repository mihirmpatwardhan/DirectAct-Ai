import { describe, expect, it } from 'vitest';
import { applyStepEvent, ROUTE_META, routeMeta, stepPhase, taskPhase } from '../taskModel.js';

const { handleEvent } = await import('../socket.js');
const { useApp } = await import('../../store/app.js');

describe('two execution modes in the UI', () => {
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
    expect(routeMeta('desktop').label).toBe('Desktop');
    expect(routeMeta('hybrid').label).toBe('Desktop');        // migrated legacy records
    expect(routeMeta('file').label).toBe('Desktop');
    expect(routeMeta('web').label).toBe('Browser');
    expect(routeMeta(undefined).label).toBe('Browser');
    expect(Object.keys(ROUTE_META).sort()).toEqual(['browser', 'desktop', 'query']);
  });

  it('stores the route decision, desktop progress and emergency stop notice from server events', () => {
    const s = () => useApp.getState();
    handleEvent({ type: 'task_route', task_id: 'd1', route: 'desktop', execution_mode: 'desktop', reason: 'You chose Desktop mode.', blocked: false,
      candidates: [{ route: 'desktop', score: 1, available: true, why: 'UIA' }], subtasks: [{ operation: 'find', goal: 'find' }],
      understood_by: 'ai' }, 'sid2', s());
    expect(s().tasks.d1.route).toBe('desktop');
    expect(s().tasks.d1.executionMode).toBe('desktop');
    expect(s().tasks.d1.routing.candidates).toHaveLength(1);
    expect(taskPhase(s().tasks.d1).label).toBe('Choosing how to do it');
    handleEvent({ type: 'task_progress', task_id: 'd1', environment: 'desktop', app: 'Mail', window: 'New message',
      phase: 'executing', current_action: 'click "Send"', controls: 42, step: 3, budget: 30,
      attachments: [{ name: 'a.pdf', verified: true }] }, 'sid2', s());
    expect(s().tasks.d1.app).toBe('Mail');
    expect(s().tasks.d1.desktop).toMatchObject({ phase: 'executing', action: 'click "Send"', controls: 42, step: 3 });
    expect(s().tasks.d1.route).toBe('desktop');            // undefined fields never erase earlier ones
    handleEvent({ type: 'emergency_stop_result', stopped: ['d1'] }, 'sid2', s());
    expect(s().messages.sid2.at(-1).content).toMatch(/Emergency stop: 1 task/);
  });

  it('keeps the chosen mode and sends it with every task', async () => {
    const { EXECUTION_MODES } = await import('../../store/app.js');
    expect(EXECUTION_MODES).toEqual(['browser', 'desktop']);
    useApp.getState().setExecutionMode('desktop');
    expect(useApp.getState().executionMode).toBe('desktop');
    useApp.getState().setExecutionMode('auto');                 // no other modes exist
    expect(useApp.getState().executionMode).toBe('desktop');
    const { socket, sendChat } = await import('../socket.js');
    const sent = [];
    const orig = socket.send;
    socket.send = (payload) => sent.push(payload);
    sendChat('s1', 'open notepad', { executionMode: 'desktop' });
    socket.send = orig;
    expect(sent[0]).toMatchObject({ type: 'chat_message', execution_mode: 'desktop' });
    expect(sent[0]).not.toHaveProperty('target_engine');
  });
});
