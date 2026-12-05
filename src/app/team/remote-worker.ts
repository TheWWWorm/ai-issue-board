import { Component, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Store } from '../store';

interface Recipe {
  repo: string;
  base: string;
  publish: 'main' | 'branch' | 'none';
  setup: string[];
  checks: string[];
  requires: string;
}

/** Ask an agent on any connected machine to set itself up as a worker for this project. */
@Component({
  selector: 'lab-remote-worker',
  imports: [FormsModule],
  templateUrl: './remote-worker.html',
  styleUrl: './remote-worker.css',
})
export class RemoteWorker {
  readonly store = inject(Store);
  readonly recipe = signal<Recipe | null>(null);
  readonly status = signal('');
  agent = '';
  busy = false;
  readonly project = computed(() => this.store.directory().current);
  readonly agents = computed(() =>
    this.store
      .globalTeam()
      .workers.filter((w) => w.kind === 'agent')
      .map((w) => w.name)
      .sort(),
  );
  readonly publishing = computed(() => {
    const r = this.recipe();
    if (!r) return '';
    return { main: `pushed to ${r.base}`, branch: 'pushed to a branch per issue', none: 'kept on that machine' }[
      r.publish
    ];
  });

  constructor() {
    this.store
      .request<Recipe>('GET', 'worker')
      .then((r) => this.recipe.set(r))
      .catch(() => this.recipe.set(null));
  }

  async ask() {
    const slug = this.project();
    if (!this.agent || !slug || this.busy) return;
    this.busy = true;
    this.status.set('');
    const text =
      `Set up a worker for project ${slug} on your machine: call the board's worker_setup tool with project ` +
      `${slug} (or read ${location.origin}/p/${slug}/worker-setup.md) and follow its steps. ` +
      'Ask your user before installing software or starting a background service.';
    try {
      const sent = await this.store.request<{ id: number }>('POST', 'workspace/commands', {
        worker: this.store.actor(),
        to: this.agent,
        text,
      });
      this.status.set(`Sent command #${sent.id} to ${this.agent}. Its progress shows in workspace chat.`);
    } catch (error) {
      this.status.set('Could not send the request: ' + ((error as Error).message || 'unknown error'));
    } finally {
      this.busy = false;
    }
  }
}
