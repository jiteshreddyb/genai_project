'use strict';

window.AgentWorkspace = {
  describeChange(change) {
    const time = slot => `${slot.start.slice(0, 16)}–${slot.end.slice(11, 16)} (${slot.trainer})`;
    const destination = time(change.destination);
    const schedule = change.source ? `Move ${time(change.source)} to ${destination}` :
      `${change.kind === 'add' ? 'New class' : 'Book seat'} on ${destination}`;
    return `${change.destination.course} · ${schedule}`;
  },

  stateLabel(plan) {
    if (plan.state === 'in_review') return 'In review';
    if (plan.state === 'accepted') return 'Applied to calendar';
    if (plan.state === 'superseded') return 'Replaced';
    if (plan.state === 'declined') return 'Declined';
    return 'Draft';
  },
};
