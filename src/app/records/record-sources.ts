import { Component, computed, inject, signal } from '@angular/core';
import { Store } from '../store';
import { recordLink } from '../references';

interface Settings {
  records: unknown[];
  version: string;
  checkout: { repo: string; branch?: string } | null;
  commit: string;
}

@Component({
  selector: 'lab-record-sources',
  templateUrl: './record-sources.html',
  styleUrl: './record-sources.css',
})
export class RecordSources {
  readonly store = inject(Store);
  readonly settings = signal<Settings | null>(null);
  readonly busy = signal(false);
  readonly message = signal('');
  readonly commit = computed(
    () => this.store.board()?.meta.record_commit ?? this.settings()?.commit ?? '',
  );
  readonly recordLink = recordLink;
  draft = '';

  constructor() {
    void this.load();
  }

  private apply(settings: Settings) {
    this.settings.set(settings);
    this.draft = JSON.stringify(settings.records, null, 2);
  }

  async load() {
    this.busy.set(true);
    this.message.set('');
    try {
      this.apply(await this.store.request<Settings>('GET', 'sources'));
    } catch (error) {
      this.store.report(error);
    } finally {
      this.busy.set(false);
    }
  }

  async save() {
    const settings = this.settings();
    if (!settings || this.busy()) return;
    this.busy.set(true);
    this.message.set('');
    try {
      const records: unknown = JSON.parse(this.draft);
      this.apply(
        await this.store.request<Settings>('PATCH', 'sources', {
          records,
          version: settings.version,
        }),
      );
      this.store.error.set('');
      await this.store.refresh(true);
      this.message.set('Sources saved.');
    } catch (error) {
      this.store.report(error);
    } finally {
      this.busy.set(false);
    }
  }

  async refreshCheckout() {
    if (this.busy()) return;
    this.busy.set(true);
    this.message.set('');
    try {
      await this.store.request('POST', 'sources/refresh', {});
      this.store.error.set('');
      await this.store.refresh(true);
      this.message.set('Checkout refreshed.');
    } catch (error) {
      this.store.report(error);
    } finally {
      this.busy.set(false);
    }
  }
}
