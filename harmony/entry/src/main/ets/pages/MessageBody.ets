import { pasteboard } from '@kit.BasicServicesKit';

interface Block {
  kind: string;
  value: string;
  language: string;
}

interface InlineText { value: string; kind: string; }

function inlineParts(value: string): InlineText[] {
  return value.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/).filter((part: string): boolean => !!part)
    .map((part: string): InlineText => {
      if (part.startsWith('`') && part.length > 2) {
        return { value: part.slice(1, -1), kind: 'code' };
      }
      if (part.startsWith('**') && part.length > 4) {
        return { value: part.slice(2, -2), kind: 'bold' };
      }
      return { value: part, kind: 'plain' };
    });
}

function markdown(value: string): Block[] {
  const result: Block[] = [];
  const pieces = value.replace(/\r\n/g, '\n').split(/^\s*```([^\n]*)\n|^\s*```[ \t]*$/m);
  for (let index = 0; index < pieces.length; index += 2) {
    const text = pieces[index] ?? '';
    if (index % 4 === 2) {
      result.push({ kind: 'code', value: text.replace(/\n$/, ''), language: pieces[index - 1]?.trim() ?? '' });
      continue;
    }
    for (const line of text.split('\n')) {
      if (/^#{1,6} /.test(line)) {
        result.push({ kind: 'heading', value: line.replace(/^#{1,6} /, ''), language: '' });
      } else if (line.trim()) {
        result.push({ kind: 'text', value: line.replace(/^\s*[-*+] /, '• '), language: '' });
      }
    }
  }
  return result;
}

@Component
export struct MessageBody {
  @Prop content: string = '';
  @State copied: number = -1;

  private async copy(value: string, index: number): Promise<void> {
    try {
      await pasteboard.getSystemPasteboard().setData(pasteboard.createData(pasteboard.MIMETYPE_TEXT_PLAIN, value));
      this.copied = index;
    } catch (_) {
      this.copied = -1;
    }
  }

  build() {
    Column({ space: 5 }) {
      ForEach(markdown(this.content), (block: Block, index: number) => {
        if (block.kind === 'code') {
          Column({ space: 5 }) {
            Row() {
              Text(block.language || '代码').fontSize(12).fontColor('#5C655B').layoutWeight(1)
              Button(this.copied === index ? '已复制' : '复制').fontSize(12).height(30).backgroundColor('#214C3B')
                .onClick(() => this.copy(block.value, index))
            }.width('100%')
            Text(block.value).fontFamily('monospace').fontSize(14).fontColor('#272D27')
              .width('100%').copyOption(CopyOptions.LocalDevice)
          }.width('100%').padding(10).backgroundColor('#E8EBE0').borderRadius(10)
        } else {
          Text() {
            ForEach(inlineParts(block.value), (part: InlineText) => {
              Span(part.value)
                .fontWeight(part.kind === 'bold' || block.kind === 'heading' ? FontWeight.Bold : FontWeight.Normal)
                .fontFamily(part.kind === 'code' ? 'monospace' : 'sans-serif')
                .fontColor(part.kind === 'code' ? '#214C3B' : '#272D27')
            })
          }.width('100%').fontSize(block.kind === 'heading' ? 18 : 16).lineHeight(24)
            .copyOption(CopyOptions.LocalDevice)
        }
      })
    }.width('100%').alignItems(HorizontalAlign.Start)
  }
}
