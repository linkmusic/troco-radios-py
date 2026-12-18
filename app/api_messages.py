"""Mensagens da API traduzidas (erros e pop-ups do painel).

O backend escreve as mensagens em português; este módulo traduz na
saída conforme o idioma do usuário/visitante:
- inglês e espanhol: todas as mensagens conhecidas;
- demais idiomas do oficial: mensagens centrais (as mais comuns),
  o restante cai no inglês;
- português: texto original.
"""

from __future__ import annotations

import re

EN = {'A confirmação não bate com a nova senha': 'The confirmation does not match the new password',
 'A nova senha precisa de ao menos 6 caracteres': 'The new password must be at least 6 characters',
 'A playlist membro é de outra estação': 'The member playlist belongs to another station',
 'A playlist não tem músicas': 'The playlist has no songs',
 "ACME/Let's Encrypt é gerenciado fora do painel nesta versão leve.": "ACME/Let's Encrypt is "
                                                                      'managed outside the panel '
                                                                      'in this lightweight '
                                                                      'version.',
 'API pública desativada para esta estação': 'Public API is disabled for this station',
 'APK maior que 300 MB': 'APK larger than 300 MB',
 'Acesso bloqueado para este IP': 'Access blocked for this IP',
 'Acesso bloqueado para este navegador': 'Access blocked for this browser',
 'Acesso bloqueado para este país': 'Access blocked for this country',
 'Acesso restrito ao administrador': 'Access restricted to the administrator',
 'Arquivo .ico inválido ou acima de 5 MB': 'Invalid .ico file or larger than 5 MB',
 'Arquivo acima do limite de upload': 'File exceeds the upload limit',
 'Arquivo da mídia não encontrado': 'Media file not found',
 'Arquivo de fallback não encontrado': 'Fallback file not found',
 'Arquivo e novo nome são obrigatórios': 'File and new name are required',
 'Arquivo não encontrado': 'File not found',
 'Arquivo não encontrado no disco': 'File not found on disk',
 'Arquivo não encontrado no disco — reenvie a música para restaurar os metadados': 'File not found '
                                                                                   'on disk — '
                                                                                   're-upload the '
                                                                                   'song to '
                                                                                   'restore its '
                                                                                   'metadata',
 'Arquivo não processável — veja em Mídia não processável': 'Unprocessable file — see '
                                                            'Unprocessable Media',
 'Arquivo não é uma imagem válida (PNG, JPG, WEBP ou GIF)': 'File is not a valid image (PNG, JPG, '
                                                            'WEBP or GIF)',
 'Arquivo vazio': 'Empty file',
 'Asset não encontrado': 'Asset not found',
 'Atualização iniciada. A instalação será reiniciada em breve.': 'Update started. The installation '
                                                                 'will restart shortly.',
 'Ação inválida': 'Invalid action',
 'Backup configurado.': 'Backup configured.',
 'Backup não encontrado': 'Backup not found',
 'Bitrate deve ser entre 8 e 512 kbps': 'Bitrate must be between 8 and 512 kbps',
 'Cache limpo.': 'Cache cleared.',
 'Caminho fora da pasta de mídia': 'Path is outside the media folder',
 'Caminho inválido': 'Invalid path',
 'Configuração guardada (o motor leve não executa Liquidsoap).': 'Configuration saved (the '
                                                                 'lightweight engine does not run '
                                                                 'Liquidsoap).',
 'Configurações salvas.': 'Settings saved.',
 'Configure o 2FA de novo (setup com a senha) e confirme em até 10 minutos': 'Set up 2FA again '
                                                                             '(setup with your '
                                                                             'password) and '
                                                                             'confirm within 10 '
                                                                             'minutes',
 'Confirme a senha atual para continuar': 'Confirm your current password to continue',
 'Crossfade deve ser entre 0 e 15 segundos': 'Crossfade must be between 0 and 15 seconds',
 'Código inválido': 'Invalid code',
 'DJ não encontrado': 'DJ not found',
 'Desafio expirado — tente entrar de novo': 'Challenge expired — try signing in again',
 'Desafio expirado — tente registrar de novo': 'Challenge expired — try registering again',
 'Dia (0-6), início e fim são obrigatórios': 'Day (0-6), start and end are required',
 'E-mail já está em uso': 'Email is already in use',
 'E-mail ou senha inválidos': 'Invalid email or password',
 'E-mail é obrigatório': 'Email is required',
 'Edição da configuração Liquidsoap desativada pelo administrador.': 'Liquidsoap configuration '
                                                                     'editing is disabled by the '
                                                                     'administrator.',
 'Envie um arquivo .mmdb (GeoLite2-Country)': 'Upload a .mmdb file (GeoLite2-Country)',
 'Envie um arquivo .sts do Stereo Tool': 'Upload a Stereo Tool .sts file',
 'Envie um arquivo de áudio (MP3, OGG, FLAC...)': 'Upload an audio file (MP3, OGG, FLAC...)',
 'Envie um arquivo de áudio para o intro': 'Upload an audio file for the intro',
 'Envie uma imagem (PNG, JPG, GIF ou WebP)': 'Upload an image (PNG, JPG, GIF or WebP)',
 'Envie uma imagem (PNG, JPG, GIF, WebP ou ICO)': 'Upload an image (PNG, JPG, GIF, WebP or ICO)',
 'Envie uma imagem (PNG, JPG, WEBP ou GIF)': 'Upload an image (PNG, JPG, WEBP or GIF)',
 'Envie uma imagem PNG, JPG, WEBP ou GIF': 'Upload a PNG, JPG, WEBP or GIF image',
 'Episódio não encontrado': 'Episode not found',
 'Episódio sem arte': 'Episode has no artwork',
 'Episódio sem mídia': 'Episode has no media',
 'Escolha uma playlist': 'Choose a playlist',
 'Esse nome é reservado para sessões de login': 'That name is reserved for login sessions',
 'Esta música já foi pedida e vai tocar em breve': 'This song was already requested and will play '
                                                   'soon',
 'Esta música não pode ser pedida': 'This song cannot be requested',
 'Esta música ou artista tocou recentemente. Aguarde um pouco antes de pedir novamente': 'This '
                                                                                         'song or '
                                                                                         'artist '
                                                                                         'played '
                                                                                         'recently. '
                                                                                         'Wait a '
                                                                                         'bit '
                                                                                         'before '
                                                                                         'requesting '
                                                                                         'again',
 'Estação não encontrada': 'Station not found',
 'Estação parada': 'Station is stopped',
 'Estação sem logo': 'Station has no logo',
 'Este IP não está na lista de permitidos': 'This IP is not on the allow list',
 'Está ao vivo — o DJ controla o áudio': 'Live now — the DJ controls the audio',
 'Exportação disponível no painel antigo.': 'Export is available in the old panel.',
 'FFmpeg indisponível para este ponto de montagem': 'FFmpeg is unavailable for this mount point',
 'FFmpeg não disponível': 'FFmpeg is not available',
 'Favicon não encontrado': 'Favicon not found',
 'Fila da playlist limpa.': 'Playlist queue cleared.',
 'Fora do horário da sua agenda de DJ': 'Outside your DJ schedule hours',
 'Formato da hora inválido (use completo, curto, zararadio ou custom)': 'Invalid time format (use '
                                                                        'completo, curto, '
                                                                        'zararadio or custom)',
 'Formato não aceito (envie áudio)': 'Format not accepted (upload audio)',
 'Gravação não encontrada': 'Recording not found',
 'HLS ainda não está pronto — tente de novo em alguns segundos': 'HLS is not ready yet — try again '
                                                                 'in a few seconds',
 'HLS desligado para esta estação': 'HLS is disabled for this station',
 'Horário do backup inválido (HHMM).': 'Invalid backup time (HHMM).',
 'Importar Liquidsoap não é suportado: o motor leve não executa scripts Liquidsoap.': 'Importing '
                                                                                      'Liquidsoap '
                                                                                      'is not '
                                                                                      'supported: '
                                                                                      'the '
                                                                                      'lightweight '
                                                                                      'engine does '
                                                                                      'not run '
                                                                                      'Liquidsoap '
                                                                                      'scripts.',
 'Informe o código atual do autenticador para trocar o 2FA': 'Enter the current authenticator code '
                                                             'to change 2FA',
 'Informe o e-mail de destino do teste.': 'Enter the test destination email.',
 'Internal Server Error': 'Internal Server Error',
 'Isso não é uma sessão de login': 'That is not a login session',
 'Item já enviado ao AutoDJ e não pode ser excluído': 'Item already sent to AutoDJ and cannot be '
                                                      'deleted',
 'Janela de repetição deve ser entre 0 e 100 músicas': 'Repeat window must be between 0 and 100 '
                                                       'songs',
 'Já existe um DJ com esse usuário': 'A DJ with that username already exists',
 'Já existe um arquivo com esse nome': 'A file with that name already exists',
 'Já existe uma pasta com esse nome': 'A folder with that name already exists',
 "Let's Encrypt não está disponível nesta instalação: o HTTPS é gerenciado fora do painel (túnel/proxy).": "Let's "
                                                                                                           'Encrypt '
                                                                                                           'is '
                                                                                                           'not '
                                                                                                           'available '
                                                                                                           'in '
                                                                                                           'this '
                                                                                                           'installation: '
                                                                                                           'HTTPS '
                                                                                                           'is '
                                                                                                           'managed '
                                                                                                           'outside '
                                                                                                           'the '
                                                                                                           'panel '
                                                                                                           '(tunnel/proxy).',
 'Limite de ouvintes atingido': 'Listener limit reached',
 'Limite de ouvintes deste mount atingido': 'Listener limit for this mount reached',
 'Lista não encontrada': 'List not found',
 'Marca salva.': 'Branding saved.',
 'Mount point não encontrado': 'Mount point not found',
 'Mount só ao vivo — nenhum DJ no ar': 'Live-only mount — no DJ on air',
 'Muitas tentativas de código. Faça login de novo.': 'Too many code attempts. Sign in again.',
 'Muitas tentativas de login. Aguarde alguns minutos e tente novamente.': 'Too many login '
                                                                          'attempts. Wait a few '
                                                                          'minutes and try again.',
 'Muitas tentativas. Configure o 2FA de novo.': 'Too many attempts. Set up 2FA again.',
 'Método de crossfade inválido': 'Invalid crossfade method',
 'Método de processamento de áudio inválido': 'Invalid audio processing method',
 'Mídia não encontrada': 'Media not found',
 'Mídia não encontrada nesta estação': 'Media not found in this station',
 'Mídia sob demanda desativada': 'On-demand media is disabled',
 'Música não encontrada': 'Song not found',
 'Música não encontrada na mídia': 'Song not found in media',
 'Música não está na playlist': 'Song is not in the playlist',
 'Música sem capa': 'Song has no cover art',
 'Nada tocando agora': 'Nothing playing now',
 'Nenhum APK enviado para esta estação': 'No APK uploaded for this station',
 'Nenhum arquivo recebido': 'No file received',
 'Nenhuma música encontrada': 'No songs found',
 'Nenhuma música encontrada no arquivo': 'No songs found in the file',
 'Nenhuma música selecionada': 'No songs selected',
 'Nome da pasta é obrigatório': 'Folder name is required',
 'Nome de arquivo inválido': 'Invalid file name',
 'Nome de mount inválido': 'Invalid mount name',
 'Now Playing estático desativado': 'Static Now Playing is disabled',
 'Não foi possível identificar a origem do que está tocando': 'Could not identify the source of '
                                                              'what is playing',
 "O CSV precisa da coluna 'filename'": "The CSV needs a 'filename' column",
 'O arquivo continua sem poder ser processado': 'The file still cannot be processed',
 'O arquivo precisa ser um APK (.apk)': 'The file must be an APK (.apk)',
 'Ordem da playlist definida.': 'Playlist order set.',
 'Parâmetros do upload inválidos': 'Invalid upload parameters',
 'Passkey desconhecida': 'Unknown passkey',
 'Pasta inválida': 'Invalid folder',
 'Pedido não encontrado': 'Request not found',
 'Pedido não encontrado ou já atendido': 'Request not found or already fulfilled',
 'Pedidos bloqueados no horário atual da programação': 'Requests are blocked at the current '
                                                       'schedule time',
 'Pedidos de música desativados nesta estação': 'Song requests are disabled for this station',
 'Pedidos pendentes limpos.': 'Pending requests cleared.',
 'Playlist aplicada às pastas.': 'Playlist applied to folders.',
 'Playlist de destino não encontrada': 'Destination playlist not found',
 'Playlist não encontrada': 'Playlist not found',
 'Podcast não encontrado': 'Podcast not found',
 'Podcast sem arte': 'Podcast has no artwork',
 'Porta não encontrada': 'Port not found',
 'Prévia ainda não gerada — clique em Prévia.': 'Preview not generated yet — click Preview.',
 'Página pública desativada para esta estação': 'Public page is disabled for this station',
 'Páginas públicas desativadas para esta estação': 'Public pages are disabled for this station',
 'Reinício pela web não está disponível nesta instalação; reinicie o serviço manualmente.': 'Web '
                                                                                            'restart '
                                                                                            'is '
                                                                                            'not '
                                                                                            'available '
                                                                                            'in '
                                                                                            'this '
                                                                                            'installation; '
                                                                                            'restart '
                                                                                            'the '
                                                                                            'service '
                                                                                            'manually.',
 'Relay indisponível': 'Relay unavailable',
 'Relay para endereço local bloqueado (filter_local_user_urls)': 'Relay to a local address is '
                                                                 'blocked (filter_local_user_urls)',
 'Segmento inválido': 'Invalid segment',
 'Segmento não encontrado': 'Segment not found',
 'Selecione músicas de uma única estação por vez': 'Select songs from a single station at a time',
 'Sem arquivo de intro': 'No intro file',
 'Sem arquivo do Stereo Tool': 'No Stereo Tool file',
 'Sem foto': 'No photo',
 'Sem mudanças desde a última publicação.': 'No changes since the last publication.',
 'Sem permissão': 'Permission denied',
 'Sem permissão para editar esta estação': 'No permission to edit this station',
 'Sem permissão para esta ação': 'No permission for this action',
 'Sem permissão para gerenciar este recurso nesta estação': 'No permission to manage this resource '
                                                            'in this station',
 'Sem permissão para operar esta estação': 'No permission to operate this station',
 'Sem permissão para ver esta estação': 'No permission to view this station',
 'Sem permissão para ver os logs': 'No permission to view logs',
 'Sem permissão para ver os relatórios': 'No permission to view reports',
 'Senha atual incorreta': 'Current password is incorrect',
 'Serviço de transmissão desativado': 'Broadcast service is disabled',
 'Sessão de dois fatores expirada — faça login de novo': 'Two-factor session expired — sign in '
                                                         'again',
 'Sessão de login não é chave de API': 'A login session is not an API key',
 'Stereo Tool via equivalente FFmpeg no encoder de cada estação (Editar > AutoDJ > Pós-processamento). O binário/licença/.sts proprietários não são executados.': 'Stereo '
                                                                                                                                                                  'Tool '
                                                                                                                                                                  'runs '
                                                                                                                                                                  'via '
                                                                                                                                                                  'an '
                                                                                                                                                                  'FFmpeg '
                                                                                                                                                                  'equivalent '
                                                                                                                                                                  'in '
                                                                                                                                                                  'each '
                                                                                                                                                                  "station's "
                                                                                                                                                                  'encoder '
                                                                                                                                                                  '(Edit '
                                                                                                                                                                  '> '
                                                                                                                                                                  'AutoDJ '
                                                                                                                                                                  '> '
                                                                                                                                                                  'Post-processing). '
                                                                                                                                                                  'The '
                                                                                                                                                                  'proprietary '
                                                                                                                                                                  'binary/license/.sts '
                                                                                                                                                                  'are '
                                                                                                                                                                  'not '
                                                                                                                                                                  'executed.',
 'Streamers desativados nesta estação': 'Streamers are disabled for this station',
 'Tamanho da fila deve ser entre 1 e 20': 'Queue size must be between 1 and 20',
 'Tipo de asset desconhecido': 'Unknown asset type',
 'Tipo de webhook inválido': 'Invalid webhook type',
 'Todas as estações iniciadas.': 'All stations started.',
 'Todas as estações paradas.': 'All stations stopped.',
 'Todas as estações reiniciadas.': 'All stations restarted.',
 'Token de DJ inválido': 'Invalid DJ token',
 'Token de acesso obrigatório': 'Access token is required',
 'Token inválido': 'Invalid token',
 'Transmissão não encontrada': 'Broadcast not found',
 'URL de repositório inválida: use https://github.com/dono/repo ou git@github.com:dono/repo (sem token na URL).': 'Invalid '
                                                                                                                  'repository '
                                                                                                                  'URL: '
                                                                                                                  'use '
                                                                                                                  'https://github.com/owner/repo '
                                                                                                                  'or '
                                                                                                                  'git@github.com:owner/repo '
                                                                                                                  '(no '
                                                                                                                  'token '
                                                                                                                  'in '
                                                                                                                  'the '
                                                                                                                  'URL).',
 'Uma playlist não pode ser membro dela mesma': 'A playlist cannot be a member of itself',
 'Usuário não encontrado': 'User not found',
 'Usuário ou senha inválidos': 'Invalid username or password',
 'bitrate inválido': 'invalid bitrate',
 'chunk não existe': 'chunk does not exist',
 "direction deve ser 'up' ou 'down'": "direction must be 'up' or 'down'",
 'e-mail já existe': 'email already exists',
 'email e password são obrigatórios': 'email and password are required',
 'escolha ao menos uma estação de destino': 'choose at least one destination station',
 'formato inválido (aac, aac_he, aac_he_v2, mp3 ou opus)': 'invalid format (aac, aac_he, '
                                                           'aac_he_v2, mp3 or opus)',
 'formato inválido (mp3, aac, ogg ou opus)': 'invalid format (mp3, aac, ogg or opus)',
 'git não está instalado neste servidor.': 'git is not installed on this server.',
 'já existe um ponto de montagem com esse nome': 'a mount point with that name already exists',
 'já existe um stream HLS com esse nome': 'an HLS stream with that name already exists',
 'já existe um usuário SFTP com esse nome': 'an SFTP user with that name already exists',
 'já existe uma estação com esse link curto': 'a station with that short link already exists',
 'já existe uma função com esse nome': 'a role with that name already exists',
 "kind deve ser 'site' ou 'app'": "kind must be 'site' or 'app'",
 'link curto inválido (só letras, números, _ e -)': 'invalid short link (only letters, numbers, _ '
                                                    'and -)',
 'media_id ou custom_uri é obrigatório': 'media_id or custom_uri is required',
 'name e short_name são obrigatórios': 'name and short_name are required',
 'name é obrigatório': 'name is required',
 'nome do stream HLS: só letras, números e _': 'HLS stream name: only letters, numbers and _',
 'nome inválido': 'invalid name',
 'publicação passou do tempo limite': 'publication timed out',
 'reactivate_at inválido (use data/hora ISO)': 'invalid reactivate_at (use ISO date/time)',
 'relay_url precisa ser http:// ou https://': 'relay_url must be http:// or https://',
 'session_id é obrigatório': 'session_id is required',
 'short_name já existe': 'short_name already exists',
 'station_id é obrigatório': 'station_id is required',
 'throttle_seconds inválido': 'invalid throttle_seconds',
 'timezone inválido': 'invalid timezone',
 'title é obrigatório': 'title is required',
 'type inválido': 'invalid type',
 'url é obrigatório': 'url is required',
 'username e password são obrigatórios': 'username and password are required',
 'username é obrigatório': 'username is required',
 'Transmissão reiniciada.': 'Broadcast restarted.',
 'Transmissão recarregada.': 'Broadcast reloaded.',
 'Transmissão iniciada.': 'Broadcast started.',
 'Transmissão parada.': 'Broadcast stopped.',
 'DJ ao vivo desconectado.': 'Live DJ disconnected.',
 'Música pulada.': 'Song skipped.',
 'Algo deu errado.': 'Something went wrong.',
 'Algo deu errado no servidor. Tente de novo em instantes.': 'Something went wrong on the server. '
                                                             'Try again in a moment.',
 'Página não encontrada': 'Page not found',
 'Acesso negado': 'Access denied',
 'Erro interno': 'Internal error',
 'Serviço indisponível': 'Service unavailable',
 'Erro': 'Error'}

ES = {'A confirmação não bate com a nova senha': 'La confirmación no coincide con la nueva contraseña',
 'A nova senha precisa de ao menos 6 caracteres': 'La nueva contraseña debe tener al menos 6 '
                                                  'caracteres',
 'A playlist membro é de outra estação': 'La lista miembro pertenece a otra estación',
 'A playlist não tem músicas': 'La lista no tiene canciones',
 "ACME/Let's Encrypt é gerenciado fora do painel nesta versão leve.": "ACME/Let's Encrypt se "
                                                                      'gestiona fuera del panel en '
                                                                      'esta versión ligera.',
 'API pública desativada para esta estação': 'La API pública está desactivada para esta estación',
 'APK maior que 300 MB': 'APK mayor de 300 MB',
 'Acesso bloqueado para este IP': 'Acceso bloqueado para esta IP',
 'Acesso bloqueado para este navegador': 'Acceso bloqueado para este navegador',
 'Acesso bloqueado para este país': 'Acceso bloqueado para este país',
 'Acesso restrito ao administrador': 'Acceso restringido al administrador',
 'Arquivo .ico inválido ou acima de 5 MB': 'Archivo .ico no válido o mayor de 5 MB',
 'Arquivo acima do limite de upload': 'El archivo supera el límite de subida',
 'Arquivo da mídia não encontrado': 'Archivo multimedia no encontrado',
 'Arquivo de fallback não encontrado': 'Archivo de reserva no encontrado',
 'Arquivo e novo nome são obrigatórios': 'El archivo y el nuevo nombre son obligatorios',
 'Arquivo não encontrado': 'Archivo no encontrado',
 'Arquivo não encontrado no disco': 'Archivo no encontrado en el disco',
 'Arquivo não encontrado no disco — reenvie a música para restaurar os metadados': 'Archivo no '
                                                                                   'encontrado en '
                                                                                   'el disco: '
                                                                                   'vuelve a subir '
                                                                                   'la canción '
                                                                                   'para restaurar '
                                                                                   'los metadatos',
 'Arquivo não processável — veja em Mídia não processável': 'Archivo no procesable: consulta '
                                                            'Multimedia no procesable',
 'Arquivo não é uma imagem válida (PNG, JPG, WEBP ou GIF)': 'El archivo no es una imagen válida '
                                                            '(PNG, JPG, WEBP o GIF)',
 'Arquivo vazio': 'Archivo vacío',
 'Asset não encontrado': 'Recurso no encontrado',
 'Atualização iniciada. A instalação será reiniciada em breve.': 'Actualización iniciada. La '
                                                                 'instalación se reiniciará en '
                                                                 'breve.',
 'Ação inválida': 'Acción no válida',
 'Backup configurado.': 'Copia de seguridad configurada.',
 'Backup não encontrado': 'Copia de seguridad no encontrada',
 'Bitrate deve ser entre 8 e 512 kbps': 'La tasa de bits debe estar entre 8 y 512 kbps',
 'Cache limpo.': 'Caché limpiada.',
 'Caminho fora da pasta de mídia': 'La ruta está fuera de la carpeta multimedia',
 'Caminho inválido': 'Ruta no válida',
 'Configuração guardada (o motor leve não executa Liquidsoap).': 'Configuración guardada (el motor '
                                                                 'ligero no ejecuta Liquidsoap).',
 'Configurações salvas.': 'Configuración guardada.',
 'Configure o 2FA de novo (setup com a senha) e confirme em até 10 minutos': 'Configura el 2FA de '
                                                                             'nuevo (con tu '
                                                                             'contraseña) y '
                                                                             'confirma en 10 '
                                                                             'minutos',
 'Confirme a senha atual para continuar': 'Confirma tu contraseña actual para continuar',
 'Crossfade deve ser entre 0 e 15 segundos': 'El fundido debe estar entre 0 y 15 segundos',
 'Código inválido': 'Código no válido',
 'DJ não encontrado': 'DJ no encontrado',
 'Desafio expirado — tente entrar de novo': 'Desafío caducado: intenta iniciar sesión de nuevo',
 'Desafio expirado — tente registrar de novo': 'Desafío caducado: intenta registrarte de nuevo',
 'Dia (0-6), início e fim são obrigatórios': 'El día (0-6), el inicio y el fin son obligatorios',
 'E-mail já está em uso': 'El correo ya está en uso',
 'E-mail ou senha inválidos': 'Correo o contraseña no válidos',
 'E-mail é obrigatório': 'El correo es obligatorio',
 'Edição da configuração Liquidsoap desativada pelo administrador.': 'La edición de la '
                                                                     'configuración de Liquidsoap '
                                                                     'está desactivada por el '
                                                                     'administrador.',
 'Envie um arquivo .mmdb (GeoLite2-Country)': 'Sube un archivo .mmdb (GeoLite2-Country)',
 'Envie um arquivo .sts do Stereo Tool': 'Sube un archivo .sts de Stereo Tool',
 'Envie um arquivo de áudio (MP3, OGG, FLAC...)': 'Sube un archivo de audio (MP3, OGG, FLAC...)',
 'Envie um arquivo de áudio para o intro': 'Sube un archivo de audio para la intro',
 'Envie uma imagem (PNG, JPG, GIF ou WebP)': 'Sube una imagen (PNG, JPG, GIF o WebP)',
 'Envie uma imagem (PNG, JPG, GIF, WebP ou ICO)': 'Sube una imagen (PNG, JPG, GIF, WebP o ICO)',
 'Envie uma imagem (PNG, JPG, WEBP ou GIF)': 'Sube una imagen (PNG, JPG, WEBP o GIF)',
 'Envie uma imagem PNG, JPG, WEBP ou GIF': 'Sube una imagen PNG, JPG, WEBP o GIF',
 'Episódio não encontrado': 'Episodio no encontrado',
 'Episódio sem arte': 'El episodio no tiene portada',
 'Episódio sem mídia': 'El episodio no tiene multimedia',
 'Escolha uma playlist': 'Elige una lista',
 'Esse nome é reservado para sessões de login': 'Ese nombre está reservado para sesiones de inicio',
 'Esta música já foi pedida e vai tocar em breve': 'Esta canción ya fue pedida y sonará pronto',
 'Esta música não pode ser pedida': 'Esta canción no se puede pedir',
 'Esta música ou artista tocou recentemente. Aguarde um pouco antes de pedir novamente': 'Esta '
                                                                                         'canción '
                                                                                         'o '
                                                                                         'artista '
                                                                                         'sonó '
                                                                                         'hace '
                                                                                         'poco. '
                                                                                         'Espera '
                                                                                         'un poco '
                                                                                         'antes de '
                                                                                         'pedir de '
                                                                                         'nuevo',
 'Estação não encontrada': 'Estación no encontrada',
 'Estação parada': 'La estación está detenida',
 'Estação sem logo': 'La estación no tiene logo',
 'Este IP não está na lista de permitidos': 'Esta IP no está en la lista de permitidas',
 'Está ao vivo — o DJ controla o áudio': 'En vivo: el DJ controla el audio',
 'Exportação disponível no painel antigo.': 'La exportación está disponible en el panel antiguo.',
 'FFmpeg indisponível para este ponto de montagem': 'FFmpeg no está disponible para este punto de '
                                                    'montaje',
 'FFmpeg não disponível': 'FFmpeg no está disponible',
 'Favicon não encontrado': 'Favicon no encontrado',
 'Fila da playlist limpa.': 'Cola de la lista limpiada.',
 'Fora do horário da sua agenda de DJ': 'Fuera del horario de tu agenda de DJ',
 'Formato da hora inválido (use completo, curto, zararadio ou custom)': 'Formato de hora no válido '
                                                                        '(usa completo, curto, '
                                                                        'zararadio o custom)',
 'Formato não aceito (envie áudio)': 'Formato no aceptado (sube audio)',
 'Gravação não encontrada': 'Grabación no encontrada',
 'HLS ainda não está pronto — tente de novo em alguns segundos': 'HLS aún no está listo: inténtalo '
                                                                 'de nuevo en unos segundos',
 'HLS desligado para esta estação': 'HLS está desactivado para esta estación',
 'Horário do backup inválido (HHMM).': 'Hora de copia no válida (HHMM).',
 'Importar Liquidsoap não é suportado: o motor leve não executa scripts Liquidsoap.': 'Importar '
                                                                                      'Liquidsoap '
                                                                                      'no es '
                                                                                      'compatible: '
                                                                                      'el motor '
                                                                                      'ligero no '
                                                                                      'ejecuta '
                                                                                      'scripts de '
                                                                                      'Liquidsoap.',
 'Informe o código atual do autenticador para trocar o 2FA': 'Introduce el código actual del '
                                                             'autenticador para cambiar el 2FA',
 'Informe o e-mail de destino do teste.': 'Introduce el correo de destino de la prueba.',
 'Internal Server Error': 'Error interno del servidor',
 'Isso não é uma sessão de login': 'Eso no es una sesión de inicio',
 'Item já enviado ao AutoDJ e não pode ser excluído': 'El elemento ya se envió al AutoDJ y no se '
                                                      'puede eliminar',
 'Janela de repetição deve ser entre 0 e 100 músicas': 'La ventana de repetición debe estar entre '
                                                       '0 y 100 canciones',
 'Já existe um DJ com esse usuário': 'Ya existe un DJ con ese usuario',
 'Já existe um arquivo com esse nome': 'Ya existe un archivo con ese nombre',
 'Já existe uma pasta com esse nome': 'Ya existe una carpeta con ese nombre',
 "Let's Encrypt não está disponível nesta instalação: o HTTPS é gerenciado fora do painel (túnel/proxy).": "Let's "
                                                                                                           'Encrypt '
                                                                                                           'no '
                                                                                                           'está '
                                                                                                           'disponible '
                                                                                                           'en '
                                                                                                           'esta '
                                                                                                           'instalación: '
                                                                                                           'el '
                                                                                                           'HTTPS '
                                                                                                           'se '
                                                                                                           'gestiona '
                                                                                                           'fuera '
                                                                                                           'del '
                                                                                                           'panel '
                                                                                                           '(túnel/proxy).',
 'Limite de ouvintes atingido': 'Límite de oyentes alcanzado',
 'Limite de ouvintes deste mount atingido': 'Límite de oyentes de este montaje alcanzado',
 'Lista não encontrada': 'Lista no encontrada',
 'Marca salva.': 'Marca guardada.',
 'Mount point não encontrado': 'Punto de montaje no encontrado',
 'Mount só ao vivo — nenhum DJ no ar': 'Montaje solo en vivo: ningún DJ al aire',
 'Muitas tentativas de código. Faça login de novo.': 'Demasiados intentos de código. Inicia sesión '
                                                     'de nuevo.',
 'Muitas tentativas de login. Aguarde alguns minutos e tente novamente.': 'Demasiados intentos de '
                                                                          'inicio de sesión. '
                                                                          'Espera unos minutos e '
                                                                          'inténtalo de nuevo.',
 'Muitas tentativas. Configure o 2FA de novo.': 'Demasiados intentos. Configura el 2FA de nuevo.',
 'Método de crossfade inválido': 'Método de fundido no válido',
 'Método de processamento de áudio inválido': 'Método de procesamiento de audio no válido',
 'Mídia não encontrada': 'Multimedia no encontrada',
 'Mídia não encontrada nesta estação': 'Multimedia no encontrada en esta estación',
 'Mídia sob demanda desativada': 'El contenido a la carta está desactivado',
 'Música não encontrada': 'Canción no encontrada',
 'Música não encontrada na mídia': 'Canción no encontrada en la biblioteca',
 'Música não está na playlist': 'La canción no está en la lista',
 'Música sem capa': 'La canción no tiene portada',
 'Nada tocando agora': 'Nada sonando ahora',
 'Nenhum APK enviado para esta estação': 'No hay APK subido para esta estación',
 'Nenhum arquivo recebido': 'No se recibió ningún archivo',
 'Nenhuma música encontrada': 'No se encontraron canciones',
 'Nenhuma música encontrada no arquivo': 'No se encontraron canciones en el archivo',
 'Nenhuma música selecionada': 'Ninguna canción seleccionada',
 'Nome da pasta é obrigatório': 'El nombre de la carpeta es obligatorio',
 'Nome de arquivo inválido': 'Nombre de archivo no válido',
 'Nome de mount inválido': 'Nombre de montaje no válido',
 'Now Playing estático desativado': 'Now Playing estático desactivado',
 'Não foi possível identificar a origem do que está tocando': 'No se pudo identificar el origen de '
                                                              'lo que suena',
 "O CSV precisa da coluna 'filename'": "El CSV necesita la columna 'filename'",
 'O arquivo continua sem poder ser processado': 'El archivo sigue sin poder procesarse',
 'O arquivo precisa ser um APK (.apk)': 'El archivo debe ser un APK (.apk)',
 'Ordem da playlist definida.': 'Orden de la lista definido.',
 'Parâmetros do upload inválidos': 'Parámetros de subida no válidos',
 'Passkey desconhecida': 'Clave de acceso desconocida',
 'Pasta inválida': 'Carpeta no válida',
 'Pedido não encontrado': 'Petición no encontrada',
 'Pedido não encontrado ou já atendido': 'Petición no encontrada o ya atendida',
 'Pedidos bloqueados no horário atual da programação': 'Las peticiones están bloqueadas en el '
                                                       'horario actual',
 'Pedidos de música desativados nesta estação': 'Las peticiones de canciones están desactivadas en '
                                                'esta estación',
 'Pedidos pendentes limpos.': 'Peticiones pendientes limpiadas.',
 'Playlist aplicada às pastas.': 'Lista aplicada a las carpetas.',
 'Playlist de destino não encontrada': 'Lista de destino no encontrada',
 'Playlist não encontrada': 'Lista no encontrada',
 'Podcast não encontrado': 'Podcast no encontrado',
 'Podcast sem arte': 'El podcast no tiene portada',
 'Porta não encontrada': 'Puerto no encontrado',
 'Prévia ainda não gerada — clique em Prévia.': 'Vista previa aún no generada: haz clic en Vista '
                                                'previa.',
 'Página pública desativada para esta estação': 'La página pública está desactivada para esta '
                                                'estación',
 'Páginas públicas desativadas para esta estação': 'Las páginas públicas están desactivadas para '
                                                   'esta estación',
 'Reinício pela web não está disponível nesta instalação; reinicie o serviço manualmente.': 'El '
                                                                                            'reinicio '
                                                                                            'web '
                                                                                            'no '
                                                                                            'está '
                                                                                            'disponible '
                                                                                            'en '
                                                                                            'esta '
                                                                                            'instalación; '
                                                                                            'reinicia '
                                                                                            'el '
                                                                                            'servicio '
                                                                                            'manualmente.',
 'Relay indisponível': 'Relay no disponible',
 'Relay para endereço local bloqueado (filter_local_user_urls)': 'Relay a una dirección local '
                                                                 'bloqueado '
                                                                 '(filter_local_user_urls)',
 'Segmento inválido': 'Segmento no válido',
 'Segmento não encontrado': 'Segmento no encontrado',
 'Selecione músicas de uma única estação por vez': 'Selecciona canciones de una sola estación cada '
                                                   'vez',
 'Sem arquivo de intro': 'Sin archivo de intro',
 'Sem arquivo do Stereo Tool': 'Sin archivo de Stereo Tool',
 'Sem foto': 'Sin foto',
 'Sem mudanças desde a última publicação.': 'Sin cambios desde la última publicación.',
 'Sem permissão': 'Sin permiso',
 'Sem permissão para editar esta estação': 'Sin permiso para editar esta estación',
 'Sem permissão para esta ação': 'Sin permiso para esta acción',
 'Sem permissão para gerenciar este recurso nesta estação': 'Sin permiso para gestionar este '
                                                            'recurso en esta estación',
 'Sem permissão para operar esta estação': 'Sin permiso para operar esta estación',
 'Sem permissão para ver esta estação': 'Sin permiso para ver esta estación',
 'Sem permissão para ver os logs': 'Sin permiso para ver los registros',
 'Sem permissão para ver os relatórios': 'Sin permiso para ver los informes',
 'Senha atual incorreta': 'La contraseña actual es incorrecta',
 'Serviço de transmissão desativado': 'El servicio de emisión está desactivado',
 'Sessão de dois fatores expirada — faça login de novo': 'Sesión de dos factores caducada: inicia '
                                                         'sesión de nuevo',
 'Sessão de login não é chave de API': 'Una sesión de inicio no es una clave de API',
 'Stereo Tool via equivalente FFmpeg no encoder de cada estação (Editar > AutoDJ > Pós-processamento). O binário/licença/.sts proprietários não são executados.': 'Stereo '
                                                                                                                                                                  'Tool '
                                                                                                                                                                  'funciona '
                                                                                                                                                                  'con '
                                                                                                                                                                  'un '
                                                                                                                                                                  'equivalente '
                                                                                                                                                                  'FFmpeg '
                                                                                                                                                                  'en '
                                                                                                                                                                  'el '
                                                                                                                                                                  'codificador '
                                                                                                                                                                  'de '
                                                                                                                                                                  'cada '
                                                                                                                                                                  'estación '
                                                                                                                                                                  '(Editar '
                                                                                                                                                                  '> '
                                                                                                                                                                  'AutoDJ '
                                                                                                                                                                  '> '
                                                                                                                                                                  'Posprocesamiento). '
                                                                                                                                                                  'El '
                                                                                                                                                                  'binario/licencia/.sts '
                                                                                                                                                                  'propietarios '
                                                                                                                                                                  'no '
                                                                                                                                                                  'se '
                                                                                                                                                                  'ejecutan.',
 'Streamers desativados nesta estação': 'Los streamers están desactivados en esta estación',
 'Tamanho da fila deve ser entre 1 e 20': 'El tamaño de la cola debe estar entre 1 y 20',
 'Tipo de asset desconhecido': 'Tipo de recurso desconocido',
 'Tipo de webhook inválido': 'Tipo de webhook no válido',
 'Todas as estações iniciadas.': 'Todas las estaciones iniciadas.',
 'Todas as estações paradas.': 'Todas las estaciones detenidas.',
 'Todas as estações reiniciadas.': 'Todas las estaciones reiniciadas.',
 'Token de DJ inválido': 'Token de DJ no válido',
 'Token de acesso obrigatório': 'El token de acceso es obligatorio',
 'Token inválido': 'Token no válido',
 'Transmissão não encontrada': 'Emisión no encontrada',
 'URL de repositório inválida: use https://github.com/dono/repo ou git@github.com:dono/repo (sem token na URL).': 'URL '
                                                                                                                  'de '
                                                                                                                  'repositorio '
                                                                                                                  'no '
                                                                                                                  'válida: '
                                                                                                                  'usa '
                                                                                                                  'https://github.com/propietario/repo '
                                                                                                                  'o '
                                                                                                                  'git@github.com:propietario/repo '
                                                                                                                  '(sin '
                                                                                                                  'token '
                                                                                                                  'en '
                                                                                                                  'la '
                                                                                                                  'URL).',
 'Uma playlist não pode ser membro dela mesma': 'Una lista no puede ser miembro de sí misma',
 'Usuário não encontrado': 'Usuario no encontrado',
 'Usuário ou senha inválidos': 'Usuario o contraseña no válidos',
 'bitrate inválido': 'tasa de bits no válida',
 'chunk não existe': 'el fragmento no existe',
 "direction deve ser 'up' ou 'down'": "direction debe ser 'up' o 'down'",
 'e-mail já existe': 'el correo ya existe',
 'email e password são obrigatórios': 'email y password son obligatorios',
 'escolha ao menos uma estação de destino': 'elige al menos una estación de destino',
 'formato inválido (aac, aac_he, aac_he_v2, mp3 ou opus)': 'formato no válido (aac, aac_he, '
                                                           'aac_he_v2, mp3 u opus)',
 'formato inválido (mp3, aac, ogg ou opus)': 'formato no válido (mp3, aac, ogg u opus)',
 'git não está instalado neste servidor.': 'git no está instalado en este servidor.',
 'já existe um ponto de montagem com esse nome': 'ya existe un punto de montaje con ese nombre',
 'já existe um stream HLS com esse nome': 'ya existe un stream HLS con ese nombre',
 'já existe um usuário SFTP com esse nome': 'ya existe un usuario SFTP con ese nombre',
 'já existe uma estação com esse link curto': 'ya existe una estación con ese enlace corto',
 'já existe uma função com esse nome': 'ya existe un rol con ese nombre',
 "kind deve ser 'site' ou 'app'": "kind debe ser 'site' o 'app'",
 'link curto inválido (só letras, números, _ e -)': 'enlace corto no válido (solo letras, números, '
                                                    '_ y -)',
 'media_id ou custom_uri é obrigatório': 'media_id o custom_uri es obligatorio',
 'name e short_name são obrigatórios': 'name y short_name son obligatorios',
 'name é obrigatório': 'name es obligatorio',
 'nome do stream HLS: só letras, números e _': 'nombre del stream HLS: solo letras, números y _',
 'nome inválido': 'nombre no válido',
 'publicação passou do tempo limite': 'la publicación superó el tiempo límite',
 'reactivate_at inválido (use data/hora ISO)': 'reactivate_at no válido (usa fecha/hora ISO)',
 'relay_url precisa ser http:// ou https://': 'relay_url debe ser http:// o https://',
 'session_id é obrigatório': 'session_id es obligatorio',
 'short_name já existe': 'short_name ya existe',
 'station_id é obrigatório': 'station_id es obligatorio',
 'throttle_seconds inválido': 'throttle_seconds no válido',
 'timezone inválido': 'zona horaria no válida',
 'title é obrigatório': 'title es obligatorio',
 'type inválido': 'type no válido',
 'url é obrigatório': 'url es obligatoria',
 'username e password são obrigatórios': 'username y password son obligatorios',
 'username é obrigatório': 'username es obligatorio',
 'Transmissão reiniciada.': 'Emisión reiniciada.',
 'Transmissão recarregada.': 'Emisión recargada.',
 'Transmissão iniciada.': 'Emisión iniciada.',
 'Transmissão parada.': 'Emisión detenida.',
 'DJ ao vivo desconectado.': 'DJ en vivo desconectado.',
 'Música pulada.': 'Canción saltada.',
 'Algo deu errado.': 'Algo salió mal.',
 'Algo deu errado no servidor. Tente de novo em instantes.': 'Algo salió mal en el servidor. '
                                                             'Inténtalo de nuevo en unos '
                                                             'instantes.',
 'Página não encontrada': 'Página no encontrada',
 'Acesso negado': 'Acceso denegado',
 'Erro interno': 'Error interno',
 'Serviço indisponível': 'Servicio no disponible',
 'Erro': 'Error'}

CORE = {'de_DE': {'Sem permissão': 'Keine Berechtigung',
           'Acesso negado': 'Zugriff verweigert',
           'Página não encontrada': 'Seite nicht gefunden',
           'Erro interno': 'Interner Fehler',
           'Arquivo não encontrado': 'Datei nicht gefunden',
           'Estação não encontrada': 'Station nicht gefunden',
           'Música não encontrada': 'Titel nicht gefunden',
           'Usuário não encontrado': 'Benutzer nicht gefunden',
           'Playlist não encontrada': 'Playlist nicht gefunden',
           'Podcast não encontrado': 'Podcast nicht gefunden',
           'Mídia não encontrada': 'Medium nicht gefunden',
           'Episódio não encontrado': 'Episode nicht gefunden',
           'Gravação não encontrada': 'Aufnahme nicht gefunden',
           'Pedido não encontrado': 'Wunsch nicht gefunden',
           'Lista não encontrada': 'Liste nicht gefunden',
           'Segmento não encontrado': 'Segment nicht gefunden',
           'Backup não encontrado': 'Backup nicht gefunden',
           'DJ não encontrado': 'DJ nicht gefunden',
           'Transmissão não encontrada': 'Übertragung nicht gefunden',
           'Código inválido': 'Ungültiger Code',
           'Token inválido': 'Ungültiges Token',
           'Caminho inválido': 'Ungültiger Pfad',
           'Pasta inválida': 'Ungültiger Ordner',
           'nome inválido': 'Ungültiger Name',
           'E-mail ou senha inválidos': 'Ungültige E-Mail oder ungültiges Passwort',
           'Configurações salvas.': 'Einstellungen gespeichert.',
           'Música pulada.': 'Titel übersprungen.',
           'Transmissão iniciada.': 'Übertragung gestartet.',
           'Transmissão parada.': 'Übertragung gestoppt.',
           'Transmissão reiniciada.': 'Übertragung neu gestartet.',
           'Algo deu errado.': 'Etwas ist schiefgelaufen.',
           'Sem permissão para esta ação': 'Keine Berechtigung für diese Aktion',
           'Estação parada': 'Station ist gestoppt',
           'Nada tocando agora': 'Gerade spielt nichts'},
 'fr_FR': {'Sem permissão': 'Permission refusée',
           'Acesso negado': 'Accès refusé',
           'Página não encontrada': 'Page introuvable',
           'Erro interno': 'Erreur interne',
           'Arquivo não encontrado': 'Fichier introuvable',
           'Estação não encontrada': 'Station introuvable',
           'Música não encontrada': 'Titre introuvable',
           'Usuário não encontrado': 'Utilisateur introuvable',
           'Playlist não encontrada': 'Playlist introuvable',
           'Podcast não encontrado': 'Podcast introuvable',
           'Mídia não encontrada': 'Média introuvable',
           'Episódio não encontrado': 'Épisode introuvable',
           'Gravação não encontrada': 'Enregistrement introuvable',
           'Pedido não encontrado': 'Demande introuvable',
           'Lista não encontrada': 'Liste introuvable',
           'Segmento não encontrado': 'Segment introuvable',
           'Backup não encontrado': 'Sauvegarde introuvable',
           'DJ não encontrado': 'DJ introuvable',
           'Transmissão não encontrada': 'Diffusion introuvable',
           'Código inválido': 'Code invalide',
           'Token inválido': 'Jeton invalide',
           'Caminho inválido': 'Chemin invalide',
           'Pasta inválida': 'Dossier invalide',
           'nome inválido': 'Nom invalide',
           'E-mail ou senha inválidos': 'E-mail ou mot de passe invalide',
           'Configurações salvas.': 'Paramètres enregistrés.',
           'Música pulada.': 'Titre passé.',
           'Transmissão iniciada.': 'Diffusion démarrée.',
           'Transmissão parada.': 'Diffusion arrêtée.',
           'Transmissão reiniciada.': 'Diffusion redémarrée.',
           'Algo deu errado.': "Une erreur s'est produite.",
           'Sem permissão para esta ação': 'Permission refusée pour cette action',
           'Estação parada': 'La station est arrêtée',
           'Nada tocando agora': 'Rien en lecture'},
 'it_IT': {'Sem permissão': 'Permesso negato',
           'Acesso negado': 'Accesso negato',
           'Página não encontrada': 'Pagina non trovata',
           'Erro interno': 'Errore interno',
           'Arquivo não encontrado': 'File non trovato',
           'Estação não encontrada': 'Stazione non trovata',
           'Música não encontrada': 'Brano non trovato',
           'Usuário não encontrado': 'Utente non trovato',
           'Playlist não encontrada': 'Playlist non trovata',
           'Podcast não encontrado': 'Podcast non trovato',
           'Mídia não encontrada': 'Media non trovato',
           'Episódio não encontrado': 'Episodio non trovato',
           'Gravação não encontrada': 'Registrazione non trovata',
           'Pedido não encontrado': 'Richiesta non trovata',
           'Lista não encontrada': 'Elenco non trovato',
           'Segmento não encontrado': 'Segmento non trovato',
           'Backup não encontrado': 'Backup non trovato',
           'DJ não encontrado': 'DJ non trovato',
           'Transmissão não encontrada': 'Trasmissione non trovata',
           'Código inválido': 'Codice non valido',
           'Token inválido': 'Token non valido',
           'Caminho inválido': 'Percorso non valido',
           'Pasta inválida': 'Cartella non valida',
           'nome inválido': 'Nome non valido',
           'E-mail ou senha inválidos': 'E-mail o password non validi',
           'Configurações salvas.': 'Impostazioni salvate.',
           'Música pulada.': 'Brano saltato.',
           'Transmissão iniciada.': 'Trasmissione avviata.',
           'Transmissão parada.': 'Trasmissione fermata.',
           'Transmissão reiniciada.': 'Trasmissione riavviata.',
           'Algo deu errado.': 'Qualcosa è andato storto.',
           'Sem permissão para esta ação': 'Permesso negato per questa azione',
           'Estação parada': 'La stazione è ferma',
           'Nada tocando agora': 'Niente in riproduzione'},
 'nl_NL': {'Sem permissão': 'Geen toestemming',
           'Acesso negado': 'Toegang geweigerd',
           'Página não encontrada': 'Pagina niet gevonden',
           'Erro interno': 'Interne fout',
           'Arquivo não encontrado': 'Bestand niet gevonden',
           'Estação não encontrada': 'Station niet gevonden',
           'Música não encontrada': 'Nummer niet gevonden',
           'Usuário não encontrado': 'Gebruiker niet gevonden',
           'Playlist não encontrada': 'Afspeellijst niet gevonden',
           'Podcast não encontrado': 'Podcast niet gevonden',
           'Mídia não encontrada': 'Media niet gevonden',
           'Episódio não encontrado': 'Aflevering niet gevonden',
           'Gravação não encontrada': 'Opname niet gevonden',
           'Pedido não encontrado': 'Verzoek niet gevonden',
           'Lista não encontrada': 'Lijst niet gevonden',
           'Segmento não encontrado': 'Segment niet gevonden',
           'Backup não encontrado': 'Back-up niet gevonden',
           'DJ não encontrado': 'DJ niet gevonden',
           'Transmissão não encontrada': 'Uitzending niet gevonden',
           'Código inválido': 'Ongeldige code',
           'Token inválido': 'Ongeldig token',
           'Caminho inválido': 'Ongeldig pad',
           'Pasta inválida': 'Ongeldige map',
           'nome inválido': 'Ongeldige naam',
           'E-mail ou senha inválidos': 'Ongeldig e-mailadres of wachtwoord',
           'Configurações salvas.': 'Instellingen opgeslagen.',
           'Música pulada.': 'Nummer overgeslagen.',
           'Transmissão iniciada.': 'Uitzending gestart.',
           'Transmissão parada.': 'Uitzending gestopt.',
           'Transmissão reiniciada.': 'Uitzending herstart.',
           'Algo deu errado.': 'Er ging iets mis.',
           'Sem permissão para esta ação': 'Geen toestemming voor deze actie',
           'Estação parada': 'Station is gestopt',
           'Nada tocando agora': 'Er speelt nu niets'},
 'pl_PL': {'Sem permissão': 'Brak uprawnień',
           'Acesso negado': 'Odmowa dostępu',
           'Página não encontrada': 'Nie znaleziono strony',
           'Erro interno': 'Błąd wewnętrzny',
           'Arquivo não encontrado': 'Nie znaleziono pliku',
           'Estação não encontrada': 'Nie znaleziono stacji',
           'Música não encontrada': 'Nie znaleziono utworu',
           'Usuário não encontrado': 'Nie znaleziono użytkownika',
           'Playlist não encontrada': 'Nie znaleziono playlisty',
           'Podcast não encontrado': 'Nie znaleziono podcastu',
           'Mídia não encontrada': 'Nie znaleziono mediów',
           'Episódio não encontrado': 'Nie znaleziono odcinka',
           'Gravação não encontrada': 'Nie znaleziono nagrania',
           'Pedido não encontrado': 'Nie znaleziono prośby',
           'Lista não encontrada': 'Nie znaleziono listy',
           'Segmento não encontrado': 'Nie znaleziono segmentu',
           'Backup não encontrado': 'Nie znaleziono kopii zapasowej',
           'DJ não encontrado': 'Nie znaleziono DJ-a',
           'Transmissão não encontrada': 'Nie znaleziono transmisji',
           'Código inválido': 'Nieprawidłowy kod',
           'Token inválido': 'Nieprawidłowy token',
           'Caminho inválido': 'Nieprawidłowa ścieżka',
           'Pasta inválida': 'Nieprawidłowy folder',
           'nome inválido': 'Nieprawidłowa nazwa',
           'E-mail ou senha inválidos': 'Nieprawidłowy e-mail lub hasło',
           'Configurações salvas.': 'Ustawienia zapisane.',
           'Música pulada.': 'Pominięto utwór.',
           'Transmissão iniciada.': 'Transmisja uruchomiona.',
           'Transmissão parada.': 'Transmisja zatrzymana.',
           'Transmissão reiniciada.': 'Transmisja uruchomiona ponownie.',
           'Algo deu errado.': 'Coś poszło nie tak.',
           'Sem permissão para esta ação': 'Brak uprawnień do tej czynności',
           'Estação parada': 'Stacja jest zatrzymana',
           'Nada tocando agora': 'Nic teraz nie gra'},
 'cs_CZ': {'Sem permissão': 'Bez oprávnění',
           'Acesso negado': 'Přístup odepřen',
           'Página não encontrada': 'Stránka nenalezena',
           'Erro interno': 'Interní chyba',
           'Arquivo não encontrado': 'Soubor nenalezen',
           'Estação não encontrada': 'Stanice nenalezena',
           'Música não encontrada': 'Skladba nenalezena',
           'Usuário não encontrado': 'Uživatel nenalezen',
           'Playlist não encontrada': 'Playlist nenalezen',
           'Podcast não encontrado': 'Podcast nenalezen',
           'Mídia não encontrada': 'Médium nenalezeno',
           'Episódio não encontrado': 'Epizoda nenalezena',
           'Gravação não encontrada': 'Záznam nenalezen',
           'Pedido não encontrado': 'Požadavek nenalezen',
           'Lista não encontrada': 'Seznam nenalezen',
           'Segmento não encontrado': 'Segment nenalezen',
           'Backup não encontrado': 'Záloha nenalezena',
           'DJ não encontrado': 'DJ nenalezen',
           'Transmissão não encontrada': 'Vysílání nenalezeno',
           'Código inválido': 'Neplatný kód',
           'Token inválido': 'Neplatný token',
           'Caminho inválido': 'Neplatná cesta',
           'Pasta inválida': 'Neplatná složka',
           'nome inválido': 'Neplatný název',
           'E-mail ou senha inválidos': 'Neplatný e-mail nebo heslo',
           'Configurações salvas.': 'Nastavení uloženo.',
           'Música pulada.': 'Skladba přeskočena.',
           'Transmissão iniciada.': 'Vysílání spuštěno.',
           'Transmissão parada.': 'Vysílání zastaveno.',
           'Transmissão reiniciada.': 'Vysílání restartováno.',
           'Algo deu errado.': 'Něco se pokazilo.',
           'Sem permissão para esta ação': 'Bez oprávnění k této akci',
           'Estação parada': 'Stanice je zastavena',
           'Nada tocando agora': 'Právě nic nehraje'},
 'el_GR': {'Sem permissão': 'Δεν έχετε άδεια',
           'Acesso negado': 'Η πρόσβαση απορρίφθηκε',
           'Página não encontrada': 'Η σελίδα δεν βρέθηκε',
           'Erro interno': 'Εσωτερικό σφάλμα',
           'Arquivo não encontrado': 'Το αρχείο δεν βρέθηκε',
           'Estação não encontrada': 'Ο σταθμός δεν βρέθηκε',
           'Música não encontrada': 'Το τραγούδι δεν βρέθηκε',
           'Usuário não encontrado': 'Ο χρήστης δεν βρέθηκε',
           'Playlist não encontrada': 'Η λίστα δεν βρέθηκε',
           'Podcast não encontrado': 'Το podcast δεν βρέθηκε',
           'Mídia não encontrada': 'Το μέσο δεν βρέθηκε',
           'Episódio não encontrado': 'Το επεισόδιο δεν βρέθηκε',
           'Gravação não encontrada': 'Η εγγραφή δεν βρέθηκε',
           'Pedido não encontrado': 'Το αίτημα δεν βρέθηκε',
           'Lista não encontrada': 'Η λίστα δεν βρέθηκε',
           'Segmento não encontrado': 'Το τμήμα δεν βρέθηκε',
           'Backup não encontrado': 'Το αντίγραφο δεν βρέθηκε',
           'DJ não encontrado': 'Ο DJ δεν βρέθηκε',
           'Transmissão não encontrada': 'Η μετάδοση δεν βρέθηκε',
           'Código inválido': 'Μη έγκυρος κωδικός',
           'Token inválido': 'Μη έγκυρο διακριτικό',
           'Caminho inválido': 'Μη έγκυρη διαδρομή',
           'Pasta inválida': 'Μη έγκυρος φάκελος',
           'nome inválido': 'Μη έγκυρο όνομα',
           'E-mail ou senha inválidos': 'Μη έγκυρο e-mail ή κωδικός',
           'Configurações salvas.': 'Οι ρυθμίσεις αποθηκεύτηκαν.',
           'Música pulada.': 'Το τραγούδι παραλείφθηκε.',
           'Transmissão iniciada.': 'Η μετάδοση ξεκίνησε.',
           'Transmissão parada.': 'Η μετάδοση σταμάτησε.',
           'Transmissão reiniciada.': 'Η μετάδοση επανεκκινήθηκε.',
           'Algo deu errado.': 'Κάτι πήγε στραβά.',
           'Sem permissão para esta ação': 'Δεν έχετε άδεια για αυτή την ενέργεια',
           'Estação parada': 'Ο σταθμός είναι σταματημένος',
           'Nada tocando agora': 'Δεν παίζει τίποτα τώρα'},
 'hu_HU': {'Sem permissão': 'Nincs jogosultság',
           'Acesso negado': 'Hozzáférés megtagadva',
           'Página não encontrada': 'Az oldal nem található',
           'Erro interno': 'Belső hiba',
           'Arquivo não encontrado': 'A fájl nem található',
           'Estação não encontrada': 'Az állomás nem található',
           'Música não encontrada': 'A dal nem található',
           'Usuário não encontrado': 'A felhasználó nem található',
           'Playlist não encontrada': 'A lejátszási lista nem található',
           'Podcast não encontrado': 'A podcast nem található',
           'Mídia não encontrada': 'A média nem található',
           'Episódio não encontrado': 'Az epizód nem található',
           'Gravação não encontrada': 'A felvétel nem található',
           'Pedido não encontrado': 'A kérés nem található',
           'Lista não encontrada': 'A lista nem található',
           'Segmento não encontrado': 'A szegmens nem található',
           'Backup não encontrado': 'A biztonsági mentés nem található',
           'DJ não encontrado': 'A DJ nem található',
           'Transmissão não encontrada': 'Az adás nem található',
           'Código inválido': 'Érvénytelen kód',
           'Token inválido': 'Érvénytelen token',
           'Caminho inválido': 'Érvénytelen útvonal',
           'Pasta inválida': 'Érvénytelen mappa',
           'nome inválido': 'Érvénytelen név',
           'E-mail ou senha inválidos': 'Érvénytelen e-mail vagy jelszó',
           'Configurações salvas.': 'Beállítások mentve.',
           'Música pulada.': 'Dal átugorva.',
           'Transmissão iniciada.': 'Adás elindítva.',
           'Transmissão parada.': 'Adás leállítva.',
           'Transmissão reiniciada.': 'Adás újraindítva.',
           'Algo deu errado.': 'Valami hiba történt.',
           'Sem permissão para esta ação': 'Nincs jogosultság ehhez a művelethez',
           'Estação parada': 'Az állomás le van állítva',
           'Nada tocando agora': 'Most semmi sem szól'},
 'nb_NO': {'Sem permissão': 'Ingen tillatelse',
           'Acesso negado': 'Tilgang nektet',
           'Página não encontrada': 'Siden ble ikke funnet',
           'Erro interno': 'Intern feil',
           'Arquivo não encontrado': 'Filen ble ikke funnet',
           'Estação não encontrada': 'Stasjonen ble ikke funnet',
           'Música não encontrada': 'Sangen ble ikke funnet',
           'Usuário não encontrado': 'Brukeren ble ikke funnet',
           'Playlist não encontrada': 'Spillelisten ble ikke funnet',
           'Podcast não encontrado': 'Podcasten ble ikke funnet',
           'Mídia não encontrada': 'Mediet ble ikke funnet',
           'Episódio não encontrado': 'Episoden ble ikke funnet',
           'Gravação não encontrada': 'Opptaket ble ikke funnet',
           'Pedido não encontrado': 'Ønsket ble ikke funnet',
           'Lista não encontrada': 'Listen ble ikke funnet',
           'Segmento não encontrado': 'Segmentet ble ikke funnet',
           'Backup não encontrado': 'Sikkerhetskopien ble ikke funnet',
           'DJ não encontrado': 'DJ-en ble ikke funnet',
           'Transmissão não encontrada': 'Sendingen ble ikke funnet',
           'Código inválido': 'Ugyldig kode',
           'Token inválido': 'Ugyldig token',
           'Caminho inválido': 'Ugyldig bane',
           'Pasta inválida': 'Ugyldig mappe',
           'nome inválido': 'Ugyldig navn',
           'E-mail ou senha inválidos': 'Ugyldig e-post eller passord',
           'Configurações salvas.': 'Innstillinger lagret.',
           'Música pulada.': 'Sang hoppet over.',
           'Transmissão iniciada.': 'Sending startet.',
           'Transmissão parada.': 'Sending stoppet.',
           'Transmissão reiniciada.': 'Sending startet på nytt.',
           'Algo deu errado.': 'Noe gikk galt.',
           'Sem permissão para esta ação': 'Ingen tillatelse til denne handlingen',
           'Estação parada': 'Stasjonen er stoppet',
           'Nada tocando agora': 'Ingenting spilles nå'},
 'sv_SE': {'Sem permissão': 'Ingen behörighet',
           'Acesso negado': 'Åtkomst nekad',
           'Página não encontrada': 'Sidan hittades inte',
           'Erro interno': 'Internt fel',
           'Arquivo não encontrado': 'Filen hittades inte',
           'Estação não encontrada': 'Stationen hittades inte',
           'Música não encontrada': 'Låten hittades inte',
           'Usuário não encontrado': 'Användaren hittades inte',
           'Playlist não encontrada': 'Spellistan hittades inte',
           'Podcast não encontrado': 'Podcasten hittades inte',
           'Mídia não encontrada': 'Mediet hittades inte',
           'Episódio não encontrado': 'Avsnittet hittades inte',
           'Gravação não encontrada': 'Inspelningen hittades inte',
           'Pedido não encontrado': 'Önskningen hittades inte',
           'Lista não encontrada': 'Listan hittades inte',
           'Segmento não encontrado': 'Segmentet hittades inte',
           'Backup não encontrado': 'Säkerhetskopian hittades inte',
           'DJ não encontrado': 'DJ:n hittades inte',
           'Transmissão não encontrada': 'Sändningen hittades inte',
           'Código inválido': 'Ogiltig kod',
           'Token inválido': 'Ogiltig token',
           'Caminho inválido': 'Ogiltig sökväg',
           'Pasta inválida': 'Ogiltig mapp',
           'nome inválido': 'Ogiltigt namn',
           'E-mail ou senha inválidos': 'Ogiltig e-post eller lösenord',
           'Configurações salvas.': 'Inställningar sparade.',
           'Música pulada.': 'Låt hoppades över.',
           'Transmissão iniciada.': 'Sändningen startad.',
           'Transmissão parada.': 'Sändningen stoppad.',
           'Transmissão reiniciada.': 'Sändningen omstartad.',
           'Algo deu errado.': 'Något gick fel.',
           'Sem permissão para esta ação': 'Ingen behörighet för den här åtgärden',
           'Estação parada': 'Stationen är stoppad',
           'Nada tocando agora': 'Ingenting spelas nu'},
 'tr_TR': {'Sem permissão': 'İzin yok',
           'Acesso negado': 'Erişim reddedildi',
           'Página não encontrada': 'Sayfa bulunamadı',
           'Erro interno': 'İç hata',
           'Arquivo não encontrado': 'Dosya bulunamadı',
           'Estação não encontrada': 'İstasyon bulunamadı',
           'Música não encontrada': 'Şarkı bulunamadı',
           'Usuário não encontrado': 'Kullanıcı bulunamadı',
           'Playlist não encontrada': 'Çalma listesi bulunamadı',
           'Podcast não encontrado': 'Podcast bulunamadı',
           'Mídia não encontrada': 'Medya bulunamadı',
           'Episódio não encontrado': 'Bölüm bulunamadı',
           'Gravação não encontrada': 'Kayıt bulunamadı',
           'Pedido não encontrado': 'İstek bulunamadı',
           'Lista não encontrada': 'Liste bulunamadı',
           'Segmento não encontrado': 'Segment bulunamadı',
           'Backup não encontrado': 'Yedek bulunamadı',
           'DJ não encontrado': 'DJ bulunamadı',
           'Transmissão não encontrada': 'Yayın bulunamadı',
           'Código inválido': 'Geçersiz kod',
           'Token inválido': 'Geçersiz token',
           'Caminho inválido': 'Geçersiz yol',
           'Pasta inválida': 'Geçersiz klasör',
           'nome inválido': 'Geçersiz ad',
           'E-mail ou senha inválidos': 'Geçersiz e-posta veya şifre',
           'Configurações salvas.': 'Ayarlar kaydedildi.',
           'Música pulada.': 'Şarkı atlandı.',
           'Transmissão iniciada.': 'Yayın başlatıldı.',
           'Transmissão parada.': 'Yayın durduruldu.',
           'Transmissão reiniciada.': 'Yayın yeniden başlatıldı.',
           'Algo deu errado.': 'Bir şeyler ters gitti.',
           'Sem permissão para esta ação': 'Bu işlem için izin yok',
           'Estação parada': 'İstasyon durduruldu',
           'Nada tocando agora': 'Şu anda çalan bir şey yok'},
 'ru_RU': {'Sem permissão': 'Нет разрешения',
           'Acesso negado': 'Доступ запрещён',
           'Página não encontrada': 'Страница не найдена',
           'Erro interno': 'Внутренняя ошибка',
           'Arquivo não encontrado': 'Файл не найден',
           'Estação não encontrada': 'Станция не найдена',
           'Música não encontrada': 'Песня не найдена',
           'Usuário não encontrado': 'Пользователь не найден',
           'Playlist não encontrada': 'Плейлист не найден',
           'Podcast não encontrado': 'Подкаст не найден',
           'Mídia não encontrada': 'Медиа не найдено',
           'Episódio não encontrado': 'Эпизод не найден',
           'Gravação não encontrada': 'Запись не найдена',
           'Pedido não encontrado': 'Запрос не найден',
           'Lista não encontrada': 'Список не найден',
           'Segmento não encontrado': 'Сегмент не найден',
           'Backup não encontrado': 'Резервная копия не найдена',
           'DJ não encontrado': 'DJ не найден',
           'Transmissão não encontrada': 'Трансляция не найдена',
           'Código inválido': 'Неверный код',
           'Token inválido': 'Неверный токен',
           'Caminho inválido': 'Неверный путь',
           'Pasta inválida': 'Неверная папка',
           'nome inválido': 'Неверное имя',
           'E-mail ou senha inválidos': 'Неверный e-mail или пароль',
           'Configurações salvas.': 'Настройки сохранены.',
           'Música pulada.': 'Песня пропущена.',
           'Transmissão iniciada.': 'Трансляция запущена.',
           'Transmissão parada.': 'Трансляция остановлена.',
           'Transmissão reiniciada.': 'Трансляция перезапущена.',
           'Algo deu errado.': 'Что-то пошло не так.',
           'Sem permissão para esta ação': 'Нет разрешения на это действие',
           'Estação parada': 'Станция остановлена',
           'Nada tocando agora': 'Сейчас ничего не играет'},
 'uk_UA': {'Sem permissão': 'Немає дозволу',
           'Acesso negado': 'Доступ заборонено',
           'Página não encontrada': 'Сторінку не знайдено',
           'Erro interno': 'Внутрішня помилка',
           'Arquivo não encontrado': 'Файл не знайдено',
           'Estação não encontrada': 'Станцію не знайдено',
           'Música não encontrada': 'Пісню не знайдено',
           'Usuário não encontrado': 'Користувача не знайдено',
           'Playlist não encontrada': 'Плейлист не знайдено',
           'Podcast não encontrado': 'Подкаст не знайдено',
           'Mídia não encontrada': 'Медіа не знайдено',
           'Episódio não encontrado': 'Епізод не знайдено',
           'Gravação não encontrada': 'Запис не знайдено',
           'Pedido não encontrado': 'Запит не знайдено',
           'Lista não encontrada': 'Список не знайдено',
           'Segmento não encontrado': 'Сегмент не знайдено',
           'Backup não encontrado': 'Резервну копію не знайдено',
           'DJ não encontrado': 'DJ не знайдено',
           'Transmissão não encontrada': 'Трансляцію не знайдено',
           'Código inválido': 'Невірний код',
           'Token inválido': 'Невірний токен',
           'Caminho inválido': 'Невірний шлях',
           'Pasta inválida': 'Невірна папка',
           'nome inválido': 'Невірна назва',
           'E-mail ou senha inválidos': 'Невірний e-mail або пароль',
           'Configurações salvas.': 'Налаштування збережено.',
           'Música pulada.': 'Пісню пропущено.',
           'Transmissão iniciada.': 'Трансляцію запущено.',
           'Transmissão parada.': 'Трансляцію зупинено.',
           'Transmissão reiniciada.': 'Трансляцію перезапущено.',
           'Algo deu errado.': 'Щось пішло не так.',
           'Sem permissão para esta ação': 'Немає дозволу на цю дію',
           'Estação parada': 'Станцію зупинено',
           'Nada tocando agora': 'Зараз нічого не грає'},
 'ja_JP': {'Sem permissão': '権限がありません',
           'Acesso negado': 'アクセスが拒否されました',
           'Página não encontrada': 'ページが見つかりません',
           'Erro interno': '内部エラー',
           'Arquivo não encontrado': 'ファイルが見つかりません',
           'Estação não encontrada': 'ステーションが見つかりません',
           'Música não encontrada': '曲が見つかりません',
           'Usuário não encontrado': 'ユーザーが見つかりません',
           'Playlist não encontrada': 'プレイリストが見つかりません',
           'Podcast não encontrado': 'ポッドキャストが見つかりません',
           'Mídia não encontrada': 'メディアが見つかりません',
           'Episódio não encontrado': 'エピソードが見つかりません',
           'Gravação não encontrada': '録音が見つかりません',
           'Pedido não encontrado': 'リクエストが見つかりません',
           'Lista não encontrada': 'リストが見つかりません',
           'Segmento não encontrado': 'セグメントが見つかりません',
           'Backup não encontrado': 'バックアップが見つかりません',
           'DJ não encontrado': 'DJが見つかりません',
           'Transmissão não encontrada': '放送が見つかりません',
           'Código inválido': '無効なコード',
           'Token inválido': '無効なトークン',
           'Caminho inválido': '無効なパス',
           'Pasta inválida': '無効なフォルダ',
           'nome inválido': '無効な名前',
           'E-mail ou senha inválidos': 'メールアドレスまたはパスワードが無効です',
           'Configurações salvas.': '設定を保存しました。',
           'Música pulada.': '曲をスキップしました。',
           'Transmissão iniciada.': '放送を開始しました。',
           'Transmissão parada.': '放送を停止しました。',
           'Transmissão reiniciada.': '放送を再起動しました。',
           'Algo deu errado.': 'エラーが発生しました。',
           'Sem permissão para esta ação': 'この操作の権限がありません',
           'Estação parada': 'ステーションは停止しています',
           'Nada tocando agora': '現在再生中の曲はありません'},
 'ko_KR': {'Sem permissão': '권한이 없습니다',
           'Acesso negado': '접근이 거부되었습니다',
           'Página não encontrada': '페이지를 찾을 수 없습니다',
           'Erro interno': '내부 오류',
           'Arquivo não encontrado': '파일을 찾을 수 없습니다',
           'Estação não encontrada': '스테이션을 찾을 수 없습니다',
           'Música não encontrada': '곡을 찾을 수 없습니다',
           'Usuário não encontrado': '사용자를 찾을 수 없습니다',
           'Playlist não encontrada': '플레이리스트를 찾을 수 없습니다',
           'Podcast não encontrado': '팟캐스트를 찾을 수 없습니다',
           'Mídia não encontrada': '미디어를 찾을 수 없습니다',
           'Episódio não encontrado': '에피소드를 찾을 수 없습니다',
           'Gravação não encontrado': '녹음을 찾을 수 없습니다',
           'Pedido não encontrado': '요청을 찾을 수 없습니다',
           'Lista não encontrada': '목록을 찾을 수 없습니다',
           'Segmento não encontrado': '세그먼트를 찾을 수 없습니다',
           'Backup não encontrado': '백업을 찾을 수 없습니다',
           'DJ não encontrado': 'DJ를 찾을 수 없습니다',
           'Transmissão não encontrada': '방송을 찾을 수 없습니다',
           'Código inválido': '잘못된 코드',
           'Token inválido': '잘못된 토큰',
           'Caminho inválido': '잘못된 경로',
           'Pasta inválida': '잘못된 폴더',
           'nome inválido': '잘못된 이름',
           'E-mail ou senha inválidos': '이메일 또는 비밀번호가 잘못되었습니다',
           'Configurações salvas.': '설정이 저장되었습니다.',
           'Música pulada.': '곡을 건너뛰었습니다.',
           'Transmissão iniciada.': '방송이 시작되었습니다.',
           'Transmissão parada.': '방송이 중지되었습니다.',
           'Transmissão reiniciada.': '방송이 다시 시작되었습니다.',
           'Algo deu errado.': '문제가 발생했습니다.',
           'Sem permissão para esta ação': '이 작업에 대한 권한이 없습니다',
           'Estação parada': '스테이션이 중지되었습니다',
           'Nada tocando agora': '지금 재생 중인 곡이 없습니다'},
 'zh_CN': {'Sem permissão': '没有权限',
           'Acesso negado': '访问被拒绝',
           'Página não encontrada': '页面未找到',
           'Erro interno': '内部错误',
           'Arquivo não encontrado': '文件未找到',
           'Estação não encontrada': '电台未找到',
           'Música não encontrada': '歌曲未找到',
           'Usuário não encontrado': '用户未找到',
           'Playlist não encontrada': '播放列表未找到',
           'Podcast não encontrado': '播客未找到',
           'Mídia não encontrada': '媒体未找到',
           'Episódio não encontrado': '剧集未找到',
           'Gravação não encontrado': '录音未找到',
           'Pedido não encontrado': '点歌请求未找到',
           'Lista não encontrada': '列表未找到',
           'Segmento não encontrado': '片段未找到',
           'Backup não encontrado': '备份未找到',
           'DJ não encontrado': 'DJ未找到',
           'Transmissão não encontrada': '广播未找到',
           'Código inválido': '代码无效',
           'Token inválido': '令牌无效',
           'Caminho inválido': '路径无效',
           'Pasta inválida': '文件夹无效',
           'nome inválido': '名称无效',
           'E-mail ou senha inválidos': '邮箱或密码无效',
           'Configurações salvas.': '设置已保存。',
           'Música pulada.': '已跳过歌曲。',
           'Transmissão iniciada.': '广播已开始。',
           'Transmissão parada.': '广播已停止。',
           'Transmissão reiniciada.': '广播已重启。',
           'Algo deu errado.': '出了点问题。',
           'Sem permissão para esta ação': '没有执行此操作的权限',
           'Estação parada': '电台已停止',
           'Nada tocando agora': '当前没有播放内容'}}


_PATTERNS = [
    (r"^A imagem deve ter no máximo (.+) MB$",
     "The image must be at most {0} MB",
     "La imagen debe tener como máximo {0} MB"),
    (r"^Aguarde (.+) segundo\(s\) antes de pedir outra música$",
     "Wait {0} second(s) before requesting another song",
     "Espera {0} segundo(s) antes de pedir otra canción"),
    (r"^Arquivo acima do limite de (.+) MB$",
     "File exceeds the {0} MB limit",
     "El archivo supera el límite de {0} MB"),
    (r"^Ação em massa desconhecida: (.+)$",
     "Unknown bulk action: {0}", "Acción en masa desconocida: {0}"),
    (r"^Backup inválido: (.+)$",
     "Invalid backup: {0}", "Copia de seguridad no válida: {0}"),
    (r"^Campo personalizado desconhecido: (.+)$",
     "Unknown custom field: {0}", "Campo personalizado desconocido: {0}"),
    (r"^Configuração inválida: (.+)$",
     "Invalid configuration: {0}", "Configuración no válida: {0}"),
    (r"^Falha ao enviar o teste: (.+)$",
     "Failed to send the test: {0}", "Error al enviar la prueba: {0}"),
    (r"^Falta o pedaço (.+) do upload$",
     "Upload chunk {0} is missing", "Falta el fragmento {0} de la subida"),
    (r"^Fuso horário inválido: (.+)$",
     "Invalid timezone: {0}", "Zona horaria no válida: {0}"),
    (r"^Passkey inválida: (.+)$",
     "Invalid passkey: {0}", "Clave de acceso no válida: {0}"),
    (r"^Valor inválido para (.+): (.+)$",
     "Invalid value for {0}: {1}", "Valor no válido para {0}: {1}"),
    (r"^bitrate acima do máximo da estação \((.+) kbps\)$",
     "bitrate above the station maximum ({0} kbps)",
     "tasa de bits por encima del máximo de la estación ({0} kbps)"),
    (r"^limite de pontos de montagem atingido \((.+)\)$",
     "mount point limit reached ({0})",
     "límite de puntos de montaje alcanzado ({0})"),
    (r"^limite de streams HLS atingido \((.+)\)$",
     "HLS stream limit reached ({0})",
     "límite de streams HLS alcanzado ({0})"),
    (r"^não foi possível renomear a pasta: (.+)$",
     "could not rename the folder: {0}",
     "no se pudo renombrar la carpeta: {0}"),
    (r"^(.+) fora do intervalo válido\.$",
     "{0} is out of the valid range.", "{0} está fuera del rango válido."),
    (r"^(.+) inválido$",
     "Invalid {0}", "{0} no válido"),
    (r"^(.+) não encontrado$",
     "{0} not found", "{0} no encontrado"),
    (r"^(.+) precisa ser um número\.$",
     "{0} must be a number.", "{0} debe ser un número."),
    (r"^(.+) precisa ser uma URL http\(s\) válida\.$",
     "{0} must be a valid http(s) URL.",
     "{0} debe ser una URL http(s) válida."),
    (r"^Pedido recebido: (.+)\. Vai tocar em breve!$",
     "Request received: {0}. It will play soon!",
     "Petición recibida: {0}. ¡Sonará pronto!"),
]


_GENERIC = {
    "Not Found": {"es_ES": "No encontrado", "de_DE": "Nicht gefunden",
                  "fr_FR": "Introuvable", "it_IT": "Non trovato",
                  "nl_NL": "Niet gevonden", "pl_PL": "Nie znaleziono",
                  "cs_CZ": "Nenalezeno", "el_GR": "Δεν βρέθηκε",
                  "hu_HU": "Nem található", "nb_NO": "Ikke funnet",
                  "sv_SE": "Hittades inte", "tr_TR": "Bulunamadı",
                  "ru_RU": "Не найдено", "uk_UA": "Не знайдено",
                  "ja_JP": "見つかりません", "ko_KR": "찾을 수 없습니다",
                  "zh_CN": "未找到"},
    "Method Not Allowed": {"es_ES": "Método no permitido",
                           "de_DE": "Methode nicht erlaubt",
                           "fr_FR": "Méthode non autorisée",
                           "it_IT": "Metodo non consentito",
                           "nl_NL": "Methode niet toegestaan",
                           "pl_PL": "Metoda niedozwolona",
                           "cs_CZ": "Metoda není povolena",
                           "el_GR": "Η μέθοδος δεν επιτρέπεται",
                           "hu_HU": "A módszer nem engedélyezett",
                           "nb_NO": "Metoden er ikke tillatt",
                           "sv_SE": "Metoden är inte tillåten",
                           "tr_TR": "Yönteme izin verilmiyor",
                           "ru_RU": "Метод не разрешён",
                           "uk_UA": "Метод не дозволено",
                           "ja_JP": "メソッドは許可されていません",
                           "ko_KR": "허용되지 않은 메서드",
                           "zh_CN": "方法不允许"},
    "Internal Server Error": {"de_DE": "Interner Serverfehler",
                              "fr_FR": "Erreur interne du serveur",
                              "it_IT": "Errore interno del server",
                              "nl_NL": "Interne serverfout",
                              "pl_PL": "Wewnętrzny błąd serwera",
                              "cs_CZ": "Interní chyba serveru",
                              "el_GR": "Εσωτερικό σφάλμα διακομιστή",
                              "hu_HU": "Belső szerverhiba",
                              "nb_NO": "Intern serverfeil",
                              "sv_SE": "Internt serverfel",
                              "tr_TR": "İç sunucu hatası",
                              "ru_RU": "Внутренняя ошибка сервера",
                              "uk_UA": "Внутрішня помилка сервера",
                              "ja_JP": "内部サーバーエラー",
                              "ko_KR": "내부 서버 오류",
                              "zh_CN": "内部服务器错误"},
}


def translate_api_message(message, locale: str):
    """Traduz uma mensagem do backend para o idioma dado."""
    if not isinstance(message, str) or not message:
        return message
    if not locale or locale.startswith("pt"):
        return message
    generic = _GENERIC.get(message, {}).get(locale)
    if generic:
        return generic
    if locale == "es_ES":
        table, pattern_index = ES, 2
    elif locale == "en_US":
        table, pattern_index = EN, 1
    else:
        core = CORE.get(locale, {})
        if message in core:
            return core[message]
        table, pattern_index = EN, 1
    if message in table:
        return table[message]
    for pattern in _PATTERNS:
        match = re.match(pattern[0], message)
        if match:
            return pattern[pattern_index].format(*match.groups())
    return message
