import { Component, computed, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Store } from '../store';
import { Icon } from '../icon';
import { initials, lanes, labels, priorityIcons, stageIcons, Task, typeIcon } from '../models';

@Component({
  selector: 'lab-task-board',
  imports: [FormsModule, DatePipe, Icon],
  templateUrl: './task-board.html',
  styleUrl: './task-board.css',
})
export class TaskBoard {
  readonly store = inject(Store);
  readonly query = signal('');
  readonly owner = signal('');
  readonly author = signal('');
  readonly area = signal('');
  readonly source = signal('');
  readonly type = signal('');
  readonly bundle = signal('');
  readonly sources = computed(() => [...new Set(this.store.items().map((t) => t.source))].sort());
  readonly priority = signal('');
  readonly stages = lanes;
  readonly stage = signal('');
  readonly filters = signal(false);
  readonly layout = signal('board');
  readonly limit = signal(36);
  readonly labels = labels;
  readonly stageIcons = stageIcons;
  readonly priorityIcons = priorityIcons;
  readonly typeIcon = typeIcon;
  readonly initials = initials;
  readonly areas = computed(() =>
    [
      ...new Set(
        this.store
          .items()
          .map((t) => t.area)
          .filter(Boolean),
      ),
    ].sort(),
  );
  readonly authors = computed(() =>
    [
      ...new Set(
        this.store
          .items()
          .map((t) => t.author || '')
          .filter(Boolean),
      ),
    ].sort(),
  );
  readonly filtered = computed(() => {
    const words = this.query().toLowerCase().trim().split(/\s+/);
    return (
      this.store
        .items()
        .filter((t) => {
          const haystack = [t.id, t.title, t.area, t.type, t.worker, ...t.tags]
            .join(' ')
            .toLowerCase();
          return (
            words.every((w) => haystack.includes(w)) &&
            (!this.stage() || t.status === this.stage()) &&
            (!this.type() || this.type() === t.type) &&
            (!this.source() || this.source() === t.source) &&
            (!this.bundle() || this.bundle() === t.bundle) &&
            (!this.owner() || (t.worker || '-') === this.owner()) &&
            (!this.author() || t.author === this.author()) &&
            (!this.area() || t.area === this.area()) &&
            (!this.priority() || String(t.priority) === this.priority())
          );
        })
        // Claimed issues come first, so the work in progress leads every lane and the list.
        .sort(
          (a, b) =>
            Number(!a.worker) - Number(!b.worker) ||
            (a.priority || 9) - (b.priority || 9) ||
            (b.created || '').localeCompare(a.created || ''),
        )
    );
  });
  readonly columns = computed(() =>
    lanes
      .filter((l) => !this.stage() || l.state === this.stage())
      .map((l) => ({ ...l, tasks: this.filtered().filter((t) => l.state === t.status) })),
  );
  readonly metrics = computed(() => {
    const tasks = this.store.items(),
      team = this.store.team();
    return [
      { title: 'Total issues', value: tasks.length, icon: 'layers-3' },
      {
        title: 'Active',
        value: tasks.filter((t) => t.status === 'active').length,
        icon: 'circle-play',
      },
      {
        title: 'Awaiting answer',
        value: this.store.board()?.questions.filter((q) => q.state === 'open').length ?? 0,
        icon: 'circle-help',
      },
      { title: 'Workers', value: team.workers.length, icon: 'users-round' },
    ];
  });
  pick(task: Task) {
    void this.store.open(task.id);
  }
  async drop(event: DragEvent, state: string) {
    event.preventDefault();
    const id = event.dataTransfer?.getData('text/plain');
    if (id && this.store.items().some((t) => t.id === id))
      await this.store.change('PATCH', 'items/' + encodeURIComponent(id), { status: state });
  }
}
