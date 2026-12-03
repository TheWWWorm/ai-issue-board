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
  readonly picturesOnly = input(false);
  readonly label = input('Attached picture');
  readonly enabled = input(true);
  readonly immediate = input(false);
  readonly uploaded = output<string[]>();
  readonly pending = signal(0);
  readonly dragging = signal(false);

  private async send(files: File[]) {
    if (!files.length) return;
    this.pending.update((n) => n + 1);
    const uploaded = new Set<string>();
    try {
      for (const file of files) {
        const picture = supported.has(file.type);
        try {
          if (this.picturesOnly() && !picture)
            throw Error('Choose a PNG, JPEG, GIF, or WebP picture.');
          const limit = picture ? 15 : 25;
          if (file.size > limit * 1000000) throw Error(`Each file must be ${limit} MB or smaller.`);
          const data = await new Promise<string>((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result));
            reader.onerror = () => reject(Error('Cannot read file'));
            reader.readAsDataURL(file);
          });
          const { file: name } = await this.store.request<{ file: string }>(
            'POST',
            this.picturesOnly() ? 'images' : 'files',
            {
              data,
              name: file.name,
            },
          );
          if (this.immediate()) uploaded.add(name);
          else
            this.files.update((previous) =>
              previous.includes(name) ? previous : [...previous, name],
            );
        } catch (error) {
          this.store.report(error);
        }
      }
      if (uploaded.size) this.uploaded.emit([...uploaded]);
    } finally {
      this.pending.update((n) => n - 1);
    }
  }

  isFile(ref: string) {
    return ref.startsWith('files/');
  }

  url(ref: string) {
    return this.isFile(ref)
      ? 'files/' + encodeURIComponent(ref.slice(6))
      : 'images/' + encodeURIComponent(ref);
  }

  filename(ref: string) {
    return ref.slice(6).replace(/^[0-9a-f]{12,64}-/, '');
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
    const files = Array.from(event.clipboardData?.files ?? []).filter(
      (file) => !this.picturesOnly() || file.type.startsWith('image/'),
    );
    if (!this.enabled() || !files.length) return;
    event.preventDefault();
    void this.send(files);
  }
}
