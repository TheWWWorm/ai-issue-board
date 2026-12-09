import { Component, computed, inject, input, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { DatePipe } from '@angular/common';
import { initials, labels, Message, Task } from '../models';
import { References } from '../references';
import { Store } from '../store';
import { Attachments } from '../tasks/attachments';
import { Icon } from '../icon';
import { WorkerActivity } from './worker-activity';
import { RemoteWorker } from './remote-worker';

@Component({
  selector: 'lab-collaboration',
  imports: [FormsModule, DatePipe, Icon, References, Attachments, WorkerActivity, RemoteWorker],
  templateUrl: './collaboration.html',
  styleUrl: './collaboration.css',
})
export class Collaboration {
  readonly store = inject(Store);
  readonly view = input.required<string>();
  readonly global = signal(new URLSearchParams(location.search).get('room') !== 'project');
  private drafts = new Map<
    boolean,
    { text: string; recipient: string; item: string; pictures: string[] }
  >();
  pictures: string[] = [];
  readonly source = computed(() => (this.global() ? this.store.globalTeam() : this.store.team()));
  private channel() {
    return this.global() ? 'workspace/team' : 'team';
  }
  switchChannel(global: boolean) {
    if (this.busy || global === this.global()) return;
    this.drafts.set(this.global(), {
      text: this.text,
      recipient: this.recipient,
      item: this.item,
      pictures: this.pictures,
    });
    const draft = this.drafts.get(global);
    this.text = draft?.text || '';
    this.pictures = draft?.pictures || [];
    this.recipient = draft?.recipient || '';
    this.item = draft?.item || '';
    const url = new URL(location.href);
    if (global) url.searchParams.delete('room');
    else url.searchParams.set('room', 'project');
    history.replaceState(null, '', url);
    this.global.set(global);
    this.older.set([]);
    this.inbox.set(false);
  }
  mention(slug: string) {
    if (slug) this.text += (this.text && !this.text.endsWith(' ') ? ' ' : '') + '@' + slug + ' ';
  }
  imageLink(ref: string) {
    if (!this.global()) return 'images/' + ref;
    const [slug, file] = ref.split('/');
    return '/p/' + encodeURIComponent(slug) + '/images/' + encodeURIComponent(file);
  }
  issueLink(item: string) {
    const [slug, id] = this.global() ? item.split('/') : [this.store.directory().current, item];
    return this.store.projectUrl(slug, 'board', id);
  }
  readonly inbox = signal(false);
  readonly older = signal<Message[]>([]);
  readonly timeline = computed(() => {
    const unique = new Map([...this.older(), ...this.source().messages].map((m) => [m.id, m]));
    return [...unique.values()].sort((a, b) => b.id - a.id);
  });
  readonly messages = computed(() =>
    this.timeline().filter((m) => !this.inbox() || m.recipient === this.store.actor()),
  );
  readonly earliest = computed(() => this.timeline().at(-1)?.id || 0);
  async earlier() {
    try {
      const channel = this.channel();
      const rows = await this.store.request<Message[]>(
        'GET',
        channel + '/messages?before=' + this.earliest(),
      );
      if (channel !== this.channel()) return;
      this.older.update((previous) => [...rows, ...previous]);
    } catch (error) {
      this.store.report(error);
    }
  }
  readonly labels = labels;
  /** Workers whose live activity log is open. */
  readonly watching = signal(new Set<string>());
  toggleActivity(name: string) {
    this.watching.update((open) => {
      const next = new Set(open);
      if (!next.delete(name)) next.add(name);
      return next;
    });
  }
  readonly workers = computed(() => {
    const now = Date.now();
    const staleAfter = (this.store.board()?.meta.claim_stale_seconds ?? Infinity) * 1000;
    return this.store.team().workers.map((worker) => {
      const seen = worker.seen.includes(' ') ? worker.seen.replace(' ', 'T') + 'Z' : worker.seen;
      const lastActive = Date.parse(seen);
      const tasks = this.store.items().filter((task) => task.worker === worker.name);
      const doing = worker.doing;
      return {
        ...worker,
        seen,
        now: doing
          ? { ...doing, at: doing.at.includes(' ') ? doing.at.replace(' ', 'T') + 'Z' : doing.at }
          : null,
        slots: new Set(tasks.map((task) => (task.bundle ? 'bundle:' + task.bundle : task.id))).size,
        tasks: tasks.map((task) => {
          const claimed = Date.parse(task.claimed_at);
          return {
            ...task,
            age: Number.isFinite(claimed) ? this.claimAge(Math.max(0, now - claimed)) : '',
            stale: now - Math.max(claimed, lastActive || 0) >= staleAfter,
          };
        }),
      };
    });
  });
  private claimAge(milliseconds: number) {
    const minutes = Math.floor(milliseconds / 60000);
    if (minutes < 1) return 'less than a minute';
    if (minutes < 60) return minutes + ' min';
    if (minutes < 1440) return Math.floor(minutes / 60) + ' hr';
    return Math.floor(minutes / 1440) + ' days';
  }
  async releaseStale(task: Task) {
    if (this.busy) return;
    this.busy = true;
    try {
      await this.store.change('POST', 'team/release-stale', {
        item: task.id,
        worker: this.store.actor(),
        owner: task.worker,
        claimed_at: task.claimed_at,
      });
    } finally {
      this.busy = false;
    }
  }
  text = '';
  recipient = '';
  item = '';
  busy = false;
  readonly initials = initials;
  async rename(name: string, display: string) {
    if (this.busy) return;
    this.busy = true;
    try {
      await this.store.change('POST', 'workspace/team/rename', { name, display });
    } finally {
      this.busy = false;
    }
  }
  private retry: { signature: string; id: string } | null = null;
  async send() {
    if (this.busy || (!this.text.trim() && !this.pictures.length)) return;
    this.busy = true;
    try {
      const body = {
        worker: this.store.actor(),
        text: this.text,
        images: this.global()
          ? this.pictures.map((file) => this.store.directory().current + '/' + file)
          : this.pictures,
        recipient: this.recipient,
        item:
          this.item.trim() && this.global()
            ? this.store.directory().current + '/' + this.item.trim()
            : this.item.trim(),
      };
      const signature = this.channel() + JSON.stringify(body);
      if (this.retry?.signature !== signature)
        this.retry = {
          signature,
          id: Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) =>
            n.toString(16).padStart(8, '0'),
          ).join(''),
        };
      if (
        await this.store.change('POST', this.channel() + '/messages', {
          ...body,
          request_id: this.retry.id,
        })
      ) {
        this.text = '';
        this.pictures = [];
        this.retry = null;
      }
    } finally {
      this.busy = false;
    }
  }
}
