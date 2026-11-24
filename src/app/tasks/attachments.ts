import { Component, inject, input, model, output, signal } from '@angular/core';
import { Store } from '../store';

const supported = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);

@Component({
  selector: 'lab-attachments',
  templateUrl: './attachments.html',
  styleUrl: './attachments.css',
  host: {
    '(paste)': 'paste($event)',
    '(dragover)': 'dragOver($event)',
    '(dragleave)': 'dragging.set(false)',
    '(drop)': 'drop($event)',
    '[class.dragging]': 'dragging()',
  },
})
export class Attachments {
  private readonly store = inject(Store);
  readonly files = model<string[]>([]);
  readonly enabled = input(true);
  readonly immediate = input(false);
  readonly uploaded = output<string[]>();
  readonly pending = signal(0);
  readonly dragging = signal(false);

  private async send(files: File[]) {
    if (!files.length) return;
    this.pending.update((n) => n + 1);
    try {
      for (const file of files) {
        if (!supported.has(file.type)) throw Error('Choose a PNG, JPEG, GIF, or WebP picture.');
        if (file.size > 15000000) throw Error('Each picture must be 15 MB or smaller.');
        const data = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result));
          reader.onerror = () => reject(Error('Cannot read picture'));
          reader.readAsDataURL(file);
        });
        const { file: name } = await this.store.request<{ file: string }>('POST', 'images', {
          data,
        });
        if (this.immediate()) this.uploaded.emit([name]);
        else
          this.files.update((previous) =>
            previous.includes(name) ? previous : [...previous, name],
          );
      }
    } catch (error) {
      this.store.report(error);
    } finally {
      this.pending.update((n) => n - 1);
    }
  }

  remove(file: string) {
    this.files.update((previous) => previous.filter((name) => name !== file));
  }
  pick(input: HTMLInputElement) {
    void this.send(Array.from(input.files ?? []));
    input.value = '';
  }
  dragOver(event: DragEvent) {
    if (this.enabled() && event.dataTransfer?.types.includes('Files')) {
      event.preventDefault();
      event.dataTransfer.dropEffect = 'copy';
      this.dragging.set(true);
    }
  }
  drop(event: DragEvent) {
    this.dragging.set(false);
    const files = Array.from(event.dataTransfer?.files ?? []);
    if (!this.enabled() || !files.length) return;
    event.preventDefault();
    void this.send(files);
  }
  paste(event: ClipboardEvent) {
    const files = Array.from(event.clipboardData?.files ?? []).filter((file) =>
      file.type.startsWith('image/'),
    );
    if (!this.enabled() || !files.length) return;
    event.preventDefault();
    void this.send(files);
  }
}
