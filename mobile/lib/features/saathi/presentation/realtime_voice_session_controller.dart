import 'dart:async';

import '../../../core/models/app_models.dart';
import '../data/realtime_voice_peer.dart';
import '../data/realtime_voice_repository.dart';
import 'live_voice_session_controller.dart';
import 'voice_audio_playback.dart';
import 'voice_composer_controller.dart';

class RealtimeVoiceSessionController extends VoiceSession {
  RealtimeVoiceSessionController({
    required this.chatId,
    required this.repository,
    required this.loadSpeech,
    required this.refreshChat,
    required this.messages,
    this.createPeer = RealtimeVoicePeer.new,
    VoiceAudioPlayback? playback,
  }) : _playback = playback ?? DeviceVoiceAudioPlayback();

  final String chatId;
  final RealtimeVoiceRepository repository;
  final AssistantSpeechLoader loadSpeech;
  final Future<void> Function(String) refreshChat;
  final LiveVoiceMessages messages;
  final RealtimeVoicePeerFactory createPeer;
  final VoiceAudioPlayback _playback;

  @override
  LiveVoiceSessionState state = LiveVoiceSessionState.ready;
  @override
  String? farmerCaption;
  @override
  String? assistantCaption;
  @override
  bool get handsFree => true;
  @override
  bool muted = false;

  RealtimeVoicePeer? _peer;
  String? _callId;
  String? _itemId;
  String? _responseId;
  String? _spokenMessageId;
  Timer? _expires;
  int _generation = 0;
  int _turn = 0;
  bool _disposed = false;
  Future<void> _playbackStopped = Future<void>.value();

  @override
  Future<void> startListening() async {
    if (_disposed ||
        (state != LiveVoiceSessionState.ready &&
            state != LiveVoiceSessionState.error)) {
      return;
    }
    final generation = ++_generation;
    state = LiveVoiceSessionState.starting;
    farmerCaption = null;
    assistantCaption = null;
    muted = false;
    _notify();
    final peer = createPeer(
      onEvent: (event) {
        if (_isCurrent(generation)) _handle(event, generation);
      },
      onDisconnect: () {
        if (_isCurrent(generation)) unawaited(_fail());
      },
    );
    _peer = peer;
    try {
      final offer = await peer.offer();
      if (!_isCurrent(generation)) return;
      final call = await repository.start(chatId, offer);
      if (!_isCurrent(generation)) {
        await _hangUp(call.id);
        return;
      }
      _callId = call.id;
      _expires = Timer(call.expiresAt.difference(DateTime.now()), () {
        unawaited(end());
      });
      await peer.connect(call.sdp);
      if (!_isCurrent(generation)) return;
      peer.setMuted(muted);
      state = LiveVoiceSessionState.listening;
      _notify();
      unawaited(_poll(generation, call.id));
    } catch (_) {
      if (_isCurrent(generation)) await _fail();
    }
  }

  void _handle(Map<String, dynamic> event, int generation) {
    switch (event) {
      case {
        'type': 'input_audio_buffer.speech_started',
        'item_id': final String id,
      }:
        _turn++;
        _itemId = id;
        _responseId = null;
        _spokenMessageId = null;
        farmerCaption = null;
        assistantCaption = null;
        _stopSpeech();
        state = LiveVoiceSessionState.listening;
      case {
        'type': 'input_audio_buffer.speech_stopped',
        'item_id': final String id,
      }:
        _itemId = id;
        state = LiveVoiceSessionState.transcribing;
      case {
            'type': 'conversation.item.input_audio_transcription.delta',
            'item_id': final String id,
            'delta': final String delta,
          }
          when id == _itemId:
        farmerCaption = '${farmerCaption ?? ''}$delta';
      case {
            'type': 'conversation.item.input_audio_transcription.completed',
            'item_id': final String id,
            'transcript': final String transcript,
          }
          when id == _itemId:
        farmerCaption = transcript;
        state = LiveVoiceSessionState.waiting;
      case {
            'type': 'response.created',
            'response': {
              'id': final String id,
              'metadata': {'saathi_turn': String()},
            },
          }
          when state == LiveVoiceSessionState.waiting:
        _responseId = id;
      case {
            'type': 'response.output_audio_transcript.delta',
            'response_id': final String id,
            'delta': final String delta,
          }
          when id == _responseId:
        assistantCaption = '${assistantCaption ?? ''}$delta';
      case {
            'type': 'output_audio_buffer.started',
            'response_id': final String id,
          }
          when id == _responseId:
        state = LiveVoiceSessionState.speaking;
      case {
            'type':
                'output_audio_buffer.stopped' || 'output_audio_buffer.cleared',
            'response_id': final String id,
          }
          when id == _responseId:
        _responseId = null;
        state = LiveVoiceSessionState.listening;
      default:
        return;
    }
    _notify();
  }

  Future<void> _poll(int generation, String callId) async {
    try {
      while (_isCurrent(generation)) {
        final awaitingReply =
            state == LiveVoiceSessionState.transcribing ||
            state == LiveVoiceSessionState.waiting;
        await Future<void>.delayed(
          Duration(milliseconds: awaitingReply ? 450 : 1800),
        );
        if (!_isCurrent(generation)) return;
        final status = await repository.status(chatId, callId);
        if (!_isCurrent(generation) || status.itemId != _itemId) continue;
        if (status.failed) {
          await _fail();
          return;
        }
        final messageId = status.messageId;
        if (messageId != null && _spokenMessageId != messageId) {
          _spokenMessageId = messageId;
          unawaited(_playReviewed(generation, _turn, messageId));
        }
      }
    } catch (_) {
      if (_isCurrent(generation)) await _fail();
    }
  }

  Future<void> _playReviewed(int generation, int turn, String messageId) async {
    try {
      final source = await loadSpeech(chatId, messageId);
      await _playbackStopped;
      if (!_isCurrent(generation) || turn != _turn) return;
      state = LiveVoiceSessionState.speaking;
      _notify();
      unawaited(_loadReviewedCaption(generation, turn, messageId));
      await _playback.play(source);
      if (_isCurrent(generation) && turn == _turn) {
        state = LiveVoiceSessionState.listening;
        _notify();
      }
    } catch (_) {
      if (_isCurrent(generation) && turn == _turn) await _fail();
    }
  }

  Future<void> _loadReviewedCaption(
    int generation,
    int turn,
    String messageId,
  ) async {
    await _refreshChat();
    if (!_isCurrent(generation) || turn != _turn) return;
    for (final message in messages()) {
      if (message.id == messageId) {
        assistantCaption = message.text;
        _notify();
        break;
      }
    }
  }

  @override
  Future<void> retry() => startListening();

  @override
  Future<void> finishFarmerTurn([List<ChatMessageModel>? messages]) async {}

  @override
  Future<void> stopSaathiAndListen() async {
    // Native audio stops on the next detected speech event.
    if (_responseId != null) return;
    _turn++;
    _stopSpeech();
    state = LiveVoiceSessionState.listening;
    _notify();
  }

  @override
  Future<void> toggleMute() async {
    muted = !muted;
    _peer?.setMuted(muted);
    _notify();
  }

  @override
  Future<void> pause() async {
    if (state == LiveVoiceSessionState.ended ||
        state == LiveVoiceSessionState.ready) {
      return;
    }
    state = LiveVoiceSessionState.ready;
    await _disconnect();
  }

  @override
  Future<void> end() async {
    if (state == LiveVoiceSessionState.ended) return;
    state = LiveVoiceSessionState.ended;
    await _disconnect();
  }

  Future<void> _fail() async {
    state = LiveVoiceSessionState.error;
    await _disconnect();
  }

  Future<void> _disconnect() async {
    _generation++;
    _expires?.cancel();
    _expires = null;
    final peer = _peer;
    final callId = _callId;
    _peer = null;
    _callId = null;
    _itemId = null;
    _responseId = null;
    _spokenMessageId = null;
    _stopSpeech();
    _notify();
    await Future.wait([
      if (peer != null) _closePeer(peer),
      if (callId != null) _hangUp(callId),
      _playbackStopped,
    ]);
    if (callId != null) unawaited(_refreshChat());
  }

  void _stopSpeech() {
    _playbackStopped = _playback.stop().catchError((Object _) {});
  }

  Future<void> _hangUp(String callId) async {
    try {
      await repository.end(chatId, callId).timeout(const Duration(seconds: 2));
    } catch (_) {
      // The server's call deadline also covers connection loss.
    }
  }

  Future<void> _closePeer(RealtimeVoicePeer peer) async {
    try {
      await peer.close();
    } catch (_) {
      // A failed peer can already have released its native resources.
    }
  }

  Future<void> _refreshChat() async {
    try {
      await refreshChat(chatId);
    } catch (_) {
      // The chat can be fetched again from the conversation screen.
    }
  }

  bool _isCurrent(int generation) => !_disposed && _generation == generation;

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  @override
  void acceptMessages(List<ChatMessageModel> messages) {}

  @override
  void dispose() {
    _disposed = true;
    unawaited(_disconnect().whenComplete(_playback.dispose));
    super.dispose();
  }
}
