import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:krishisathi/core/network/api_client.dart';
import 'package:krishisathi/core/network/token_store.dart';
import 'package:krishisathi/features/saathi/data/realtime_voice_peer.dart';
import 'package:krishisathi/features/saathi/data/realtime_voice_repository.dart';
import 'package:krishisathi/features/saathi/presentation/live_voice_session_controller.dart';
import 'package:krishisathi/features/saathi/presentation/realtime_voice_session_controller.dart';
import 'package:krishisathi/features/saathi/presentation/voice_audio_playback.dart';

class _TokenStore extends SecureTokenStore {
  @override
  Future<AuthTokens?> read() async => AuthTokens(
    accessToken: 'test-access-token',
    refreshToken: 'test-refresh-token',
    expiresAt: DateTime.now().add(const Duration(hours: 1)),
  );
}

class _Peer extends RealtimeVoicePeer {
  _Peer({required super.onEvent, required super.onDisconnect});
  bool micMuted = true;
  bool closed = false;

  @override
  Future<String> offer() async => 'offer';
  @override
  Future<void> connect(String answer) async => expect(answer, 'answer');
  @override
  void setMuted(bool muted) => micMuted = muted;
  @override
  Future<void> close() async => closed = true;
}

class _Playback implements VoiceAudioPlayback {
  int stops = 0;

  @override
  Stream<void> get onComplete => const Stream.empty();
  @override
  Future<void> play(AuthenticatedResource source) async {}
  @override
  Future<void> stop() async => stops++;
  @override
  Future<void> dispose() async {}
}

void main() {
  test('realtime requests use the deployed API prefix', () async {
    final paths = <String>[];
    final api = ApiClient(
      baseUri: Uri.parse('https://example.test'),
      tokenStore: _TokenStore(),
      client: MockClient((request) async {
        paths.add(request.url.path);
        return http.Response('{"enabled":true}', 200);
      }),
    );
    expect(await RealtimeVoiceRepository(api).isEnabled(), isTrue);
    expect(paths, ['/api/v1/voice/realtime']);
  });

  testWidgets('speech interrupts a native reply and removes stale captions', (
    tester,
  ) async {
    late _Peer peer;
    final playback = _Playback();
    final requests = <String>[];
    final api = ApiClient(
      baseUri: Uri.parse('https://example.test'),
      tokenStore: _TokenStore(),
      client: MockClient((request) async {
        requests.add(request.method);
        if (request.method == 'DELETE') return http.Response('', 204);
        return http.Response(
          '{"call_id":"call","sdp":"answer","expires_at":"2099-01-01T00:00:00Z"}',
          200,
        );
      }),
    );
    final controller = RealtimeVoiceSessionController(
      chatId: 'chat',
      repository: RealtimeVoiceRepository(api),
      loadSpeech: (_, _) => throw StateError('Native turns use WebRTC audio'),
      refreshChat: (_) async {},
      messages: () => [],
      playback: playback,
      createPeer: ({required onEvent, required onDisconnect}) {
        peer = _Peer(onEvent: onEvent, onDisconnect: onDisconnect);
        return peer;
      },
    );
    await controller.startListening();
    expect(controller.state, LiveVoiceSessionState.listening);
    expect(peer.micMuted, isFalse);
    await controller.toggleMute();
    expect(peer.micMuted, isTrue);
    await controller.toggleMute();

    peer.onEvent({
      'type': 'input_audio_buffer.speech_started',
      'item_id': 'first',
    });
    peer.onEvent({
      'type': 'conversation.item.input_audio_transcription.completed',
      'item_id': 'first',
      'transcript': 'Hello',
    });
    peer.onEvent({
      'type': 'response.created',
      'response': {
        'id': 'reply',
        'metadata': {'saathi_turn': 'token'},
      },
    });
    peer.onEvent({
      'type': 'output_audio_buffer.started',
      'response_id': 'reply',
    });
    peer.onEvent({
      'type': 'response.output_audio_transcript.delta',
      'response_id': 'reply',
      'delta': 'Hello!',
    });
    expect(controller.state, LiveVoiceSessionState.speaking);
    expect(controller.assistantCaption, 'Hello!');

    final stops = playback.stops;
    peer.onEvent({
      'type': 'input_audio_buffer.speech_started',
      'item_id': 'second',
    });
    peer.onEvent({
      'type': 'response.output_audio_transcript.delta',
      'response_id': 'reply',
      'delta': 'Late caption',
    });
    expect(playback.stops, stops + 1);
    expect(controller.state, LiveVoiceSessionState.listening);
    expect(controller.assistantCaption, isNull);

    await controller.end();
    expect(peer.closed, isTrue);
    expect(requests, ['POST', 'DELETE']);
    controller.dispose();
    await tester.pump(const Duration(seconds: 2));
  });
}
