import '../../../core/network/api_client.dart';

class RealtimeVoiceAnswer {
  const RealtimeVoiceAnswer(this.id, this.sdp, this.expiresAt);

  final String id;
  final String sdp;
  final DateTime expiresAt;
}

class RealtimeVoiceStatus {
  const RealtimeVoiceStatus(this.itemId, this.messageId, this.failed);

  final String? itemId;
  final String? messageId;
  final bool failed;
}

class RealtimeVoiceRepository {
  const RealtimeVoiceRepository(this.api);

  final ApiClient api;

  Future<bool> isEnabled() async {
    final payload = await api.get('/api/v1/voice/realtime');
    if (payload case {'enabled': true}) return true;
    return false;
  }

  Future<RealtimeVoiceAnswer> start(String chatId, String offer) async {
    final payload = await api.post(_path(chatId), body: {'sdp': offer});
    if (payload case {
      'call_id': final String id,
      'sdp': final String sdp,
      'expires_at': final String expiry,
    }) {
      return RealtimeVoiceAnswer(id, sdp, DateTime.parse(expiry));
    }
    throw const FormatException('Invalid voice call answer');
  }

  Future<RealtimeVoiceStatus> status(String chatId, String callId) async {
    final payload = await api.get('${_path(chatId)}/$callId');
    if (payload case {
      'input_item_id': final String? itemId,
      'review_message_id': final String? messageId,
      'turn_failed': final bool failed,
    }) {
      return RealtimeVoiceStatus(itemId, messageId, failed);
    }
    throw const FormatException('Invalid voice call status');
  }

  Future<void> end(String chatId, String callId) =>
      api.delete('${_path(chatId)}/$callId');

  String _path(String chatId) => '/api/v1/voice/chats/$chatId/realtime';
}
