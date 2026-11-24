import { Component, computed, inject, input, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { DatePipe } from '@angular/common';
import { Message } from '../models';
import { Store } from '../store';
import { Icon } from '../icon';

@Component({
  selector: 'lab-collaboration',
  imports: [FormsModule, DatePipe, Icon],
  templateUrl: './collaboration.html',
  styleUrl: './collaboration.css',
})
export class Collaboration {
  readonly store = inject(Store);
  readonly view = input.required<string>();
  readonly inbox = signal(false);
  readonly older = signal<Message[]>([]);
  readonly timeline = computed(() => {
    const unique = new Map([...this.older(), ...this.store.team().messages].map((m) => [m.id, m]));
    return [...unique.values()].sort((a, b) => b.id - a.id);
  });
  readonly messages = computed(() =>
    this.timeline().filter((m) => !this.inbox() || m.recipient === this.store.actor()),
  );
  readonly earliest = computed(() => this.timeline().at(-1)?.id || 0);
  async earlier() {
    try {
      const rows = await this.store.request<Message[]>(
        'GET',
        'team/messages?before=' + this.earliest(),
      );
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
    if (this.busy || !this.text.trim()) return;
    this.busy = true;
    try {
      const body = {
        worker: this.store.actor(),
        text: this.text,
        recipient: this.recipient,
        item: this.item.trim(),
      };
      const signature = JSON.stringify(body);
      if (this.retry?.signature !== signature) this.retry = { signature, id: crypto.randomUUID() };
      if (
        await this.store.change('POST', 'team/messages', { ...body, request_id: this.retry.id })
      ) {
        this.text = '';
        this.retry = null;
      }
    } finally {
      this.busy = false;
    }
  }
}
