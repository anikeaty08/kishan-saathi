import 'dart:async';
import 'dart:convert';

import 'package:flutter_webrtc/flutter_webrtc.dart';

typedef RealtimeVoicePeerFactory = RealtimeVoicePeer Function({
  required void Function(Map<String, dynamic>) onEvent,
  required void Function() onDisconnect,
});

/// One WebRTC peer. The app only receives provider events on the data channel.
class RealtimeVoicePeer {
  RealtimeVoicePeer({required this.onEvent, required this.onDisconnect});

  final void Function(Map<String, dynamic>) onEvent;
  final void Function() onDisconnect;
  RTCPeerConnection? _peer;
  MediaStream? _local;
  RTCDataChannel? _channel;
  final _opened = Completer<void>();
  bool _closed = false;

  Future<String> offer() async {
    final local = await navigator.mediaDevices.getUserMedia({
      'audio': {
        'echoCancellation': true,
        'noiseSuppression': true,
        'autoGainControl': true,
      },
      'video': false,
    });
    if (_closed) {
      await _stopStream(local);
      throw StateError('Call ended');
    }
    _local = local;
    setMuted(true);
    final peer = await createPeerConnection({'sdpSemantics': 'unified-plan'});
    if (_closed) {
      await peer.dispose();
      throw StateError('Call ended');
    }
    _peer = peer;
    peer.onConnectionState = (state) {
      if (!_closed &&
          (state == RTCPeerConnectionState.RTCPeerConnectionStateFailed ||
              state == RTCPeerConnectionState.RTCPeerConnectionStateClosed ||
              state ==
                  RTCPeerConnectionState.RTCPeerConnectionStateDisconnected)) {
        onDisconnect();
      }
    };
    for (final track in local.getAudioTracks()) {
      await peer.addTrack(track, local);
    }
    final channel = await peer.createDataChannel(
      'oai-events',
      RTCDataChannelInit(),
    );
    if (_closed) {
      await channel.close();
      throw StateError('Call ended');
    }
    _channel = channel;
    channel.onDataChannelState = (state) {
      if (_closed) return;
      if (state == RTCDataChannelState.RTCDataChannelOpen &&
          !_opened.isCompleted) {
        _opened.complete();
      }
      if (state == RTCDataChannelState.RTCDataChannelClosed) onDisconnect();
    };
    channel.onMessage = (message) {
      if (_closed || message.isBinary) return;
      try {
        final event = jsonDecode(message.text);
        if (event is Map<String, dynamic>) onEvent(event);
      } on FormatException {
        onDisconnect();
      }
    };
    final gathered = Completer<void>();
    peer.onIceGatheringState = (state) {
      if (state == RTCIceGatheringState.RTCIceGatheringStateComplete &&
          !gathered.isCompleted) {
        gathered.complete();
      }
    };
    await peer.setLocalDescription(
      await peer.createOffer({
        'mandatory': {
          'OfferToReceiveAudio': true,
          'OfferToReceiveVideo': false,
        },
        'optional': [],
      }),
    );
    try {
      await gathered.future.timeout(const Duration(seconds: 4));
    } on TimeoutException {
      // OpenAI supplies candidates in its answer. Use the local offer so far.
    }
    final sdp = (await peer.getLocalDescription())?.sdp;
    if (sdp == null || _closed) throw StateError('Call offer unavailable');
    return sdp;
  }

  Future<void> connect(String answer) async {
    final peer = _peer;
    if (peer == null || _closed) throw StateError('Call ended');
    await peer.setRemoteDescription(RTCSessionDescription(answer, 'answer'));
    await _opened.future.timeout(const Duration(seconds: 12));
    if (_closed) throw StateError('Call ended');
    await Helper.setSpeakerphoneOn(true);
  }

  void setMuted(bool muted) {
    for (final track in _local?.getAudioTracks() ?? <MediaStreamTrack>[]) {
      track.enabled = !muted && !_closed;
    }
  }

  Future<void> close() async {
    if (_closed) return;
    setMuted(true);
    _closed = true;
    if (!_opened.isCompleted) _opened.complete();
    final local = _local;
    try {
      if (local != null) await _stopStream(local);
    } finally {
      try {
        await _channel?.close();
      } finally {
        await _peer?.dispose();
      }
    }
  }

  static Future<void> _stopStream(MediaStream stream) async {
    try {
      for (final track in stream.getTracks()) {
        await track.stop();
      }
    } finally {
      await stream.dispose();
    }
  }
}
