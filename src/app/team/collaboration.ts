import { Component, computed, inject, input, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { DatePipe } from '@angular/common';
import { Message } from '../models';
import { References } from '../references';
import { Store } from '../store';
import { Attachments } from '../tasks/attachments';
import { Icon } from '../icon';

@Component({
  selector: 'lab-collaboration',
  imports: [FormsModule, DatePipe, Icon, References, Attachments],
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
  readonly workers = computed(() =>
    this.store
      .team()
      .workers.map((w) => ({ ...w, tasks: this.store.items().filter((t) => t.worker === w.name) })),
  );
  text = '';
  recipient = '';
  item = '';
  busy = false;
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
