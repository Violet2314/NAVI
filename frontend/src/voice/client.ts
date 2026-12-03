/** Transport for the independent realtime audio lane. Input/output is PCM16 mono 24 kHz. */
export interface VoiceEvent {
  type: string;
  delta?: string;
  transcript?: string;
  [key: string]: unknown;
}

export class NaviVoiceClient {
  private socket: WebSocket | null = null;
  private ready = false;

  constructor(private readonly onEvent: (event: VoiceEvent) => void) {}

  connect(baseUrl: string, chatId: string): Promise<void> {
    this.close();
    const url = new URL('/ws/voice', baseUrl);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    url.searchParams.set('chat_id', chatId);
    return new Promise((resolve, reject) => {
      const socket = new WebSocket(url);
      this.socket = socket;
      socket.onmessage = (message) => {
        const event: VoiceEvent = JSON.parse(message.data);
        if (event.type === 'voice.ready') {
          this.ready = true;
          resolve();
        }
        this.onEvent(event);
      };
      socket.onerror = () => reject(new Error('Realtime voice connection failed'));
      socket.onclose = (event) => {
        const wasReady = this.ready;
        this.ready = false;
        if (!wasReady) reject(new Error(event.reason || 'Realtime voice connection closed'));
        this.onEvent({ type: 'voice.closed', reason: event.reason });
      };
    });
  }

  appendPcm16(samples: Int16Array): void {
    // DataView guarantees little-endian wire encoding on every host.
    const buffer = new ArrayBuffer(samples.length * 2);
    const view = new DataView(buffer);
    samples.forEach((sample, index) => view.setInt16(index * 2, sample, true));
    const bytes = new Uint8Array(buffer);
    let binary = '';
    for (const value of bytes) binary += String.fromCharCode(value);
    this.send({ type: 'audio.append', audio: btoa(binary) });
  }

  commit(): void { this.send({ type: 'audio.commit' }); }
  interrupt(): void { this.send({ type: 'interrupt' }); }

  close(): void {
    if (this.socket?.readyState === WebSocket.OPEN && this.ready) {
      this.socket.send(JSON.stringify({ type: 'session.end' }));
    }
    this.socket?.close();
    this.socket = null;
    this.ready = false;
  }

  private send(event: VoiceEvent): void {
    if (!this.ready || this.socket?.readyState !== WebSocket.OPEN) {
      throw new Error('Voice session is not ready');
    }
    this.socket.send(JSON.stringify(event));
  }
}

/** Enqueue response.output_audio.delta chunks. Call stop() when interrupting. */
export class PcmAudioPlayer {
  private context: AudioContext | null = null;
  private nextStart = 0;
  private sources = new Set<AudioBufferSourceNode>();

  async play(base64: string): Promise<void> {
    this.context ??= new AudioContext({ sampleRate: 24000 });
    await this.context.resume();
    const raw = atob(base64);
    if (raw.length % 2) throw new Error('Malformed PCM16 audio');
    const data = Uint8Array.from(raw, (char) => char.charCodeAt(0));
    const view = new DataView(data.buffer);
    const buffer = this.context.createBuffer(1, raw.length / 2, 24000);
    const output = buffer.getChannelData(0);
    for (let index = 0; index < output.length; index++) output[index] = view.getInt16(index * 2, true) / 32768;
    const source = this.context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.context.destination);
    this.sources.add(source);
    source.onended = () => { this.sources.delete(source); source.disconnect(); };
    const start = Math.max(this.nextStart, this.context.currentTime + 0.01);
    source.start(start);
    this.nextStart = start + buffer.duration;
  }

  stop(): void {
    for (const source of this.sources) source.stop();
    this.sources.clear();
    this.nextStart = 0;
  }

  async close(): Promise<void> {
    this.stop();
    await this.context?.close();
    this.context = null;
  }
}
