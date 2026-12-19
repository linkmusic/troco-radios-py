// Esconde do painel os campos de crossfade, AutoCue, ReplayGain e
// pós-processamento (pedido do Antônio, economia de CPU). As funções
// ficam desligadas no motor; aqui é só a parte visual. O formulário
// não expõe os IDs no elemento certo, então escondemos pelo rótulo.
(function () {
  var alvos = [
    'Método do Crossfade', 'Crossfade Method',
    'Duração do Crossfade', 'Crossfade Duration',
    'Ativar AutoCue', 'Enable AutoCue',
    'Ativar ReplayGain', 'Enable ReplayGain',
    'Método do Pós-processamento', 'Audio Post-processing Method',
    'Ajuste de Desempenho do Liquidsoap', 'Liquidsoap Performance Tuning',
    'Modo inteligente: limite de alto', 'Smart Mode: High Threshold',
    'Modo inteligente: limite de baixo', 'Smart Mode: Low Threshold',
    'Modo inteligente: margem de volume', 'Smart Mode: Volume Margin',
    'Enviar Configuração do Stereo Tool',
    'Upload Stereo Tool Configuration',
    'Arquivo Fallback Personalizado', 'Custom Fallback File',
    'Arquivo de Fallback Personalizado',
    'Gerenciar web hooks', 'Manage Station Web Hooks'
  ];
  // Configurações sem efeito possível nesta instalação (escondidas
  // em vez de salvar um valor que nunca vale):
  // - use_radio_proxy: não há porta de escuta direta por estação
  //   (a porta da rádio é a do encoder); stream sempre pela web.
  // - acme_*: HTTPS é do túnel/proxy, sem ACME no painel.
  var idsEscondidos = [
    'edit_form_use_radio_proxy',
    'edit_form_acme_domains', 'edit_form_acme_email'
  ];
  function esconder() {
    idsEscondidos.forEach(function (id) {
      var el = document.getElementById(id);
      if (!el) return;
      var caixa = (id.indexOf('acme') !== -1
        ? (el.closest('fieldset') ||
           el.closest('[class*="col-md-"], .form-group, .mb-3'))
        : el.closest('[class*="col-md-"], .form-group, .mb-3'))
        || el.parentElement;
      if (caixa && caixa.style.display !== 'none') {
        caixa.style.display = 'none';
      }
    });
    var rotulos = document.querySelectorAll('label, .form-label, legend');
    rotulos.forEach(function (el) {
      var txt = (el.textContent || '').trim();
      for (var i = 0; i < alvos.length; i++) {
        if (txt.indexOf(alvos[i]) !== -1) {
          var caixa = el.closest('[class*="col-md-"], .form-group, .mb-3') || el.parentElement;
          if (caixa && caixa.style.display !== 'none') {
            caixa.style.display = 'none';
          }
          break;
        }
      }
    });
    // Seção "Processamento de Áudio" vazia (título, descrição e link
    // "Saiba mais"): esconde cada pedaço pelo texto, sem tocar em
    // outros campos. Vale para admin e dono de rádio (mesma tela).
    document.querySelectorAll('h1,h2,h3,h4,h5,h6,.card-title,.section-title,legend,strong,b').forEach(function (el) {
      var txt = (el.textContent || '').trim();
      if ((txt === 'Processamento de Áudio' || txt === 'Audio Processing') &&
          el.style.display !== 'none') {
        el.style.display = 'none';
      }
    });
    document.querySelectorAll('p, small, .form-text, .text-muted, a').forEach(function (el) {
      var txt = el.textContent || '';
      if ((txt.indexOf('Aplique processadores de áudio') !== -1 ||
           txt.indexOf('impacto na CPU do pós-processamento') !== -1 ||
           txt.indexOf('Post-processing CPU Impact') !== -1 ||
           txt.indexOf('Learn More about Post-processing') !== -1) &&
          el.style.display !== 'none') {
        el.style.display = 'none';
      }
    });

    // Software de terceiros removido do painel e da lógica
    // (Shoutcast 2 DNAS, Rocket Streaming Audio Server/RSAS,
    // Stereo Tool, MaxMind GeoLite): esconde o item de menu e os
    // cards/seções pelo título, sem tocar no resto da página.
    var terceiros = [
      'Software de terceiros', 'Third-Party Software',
      'Shoutcast 2 DNAS', 'Shoutcast DNAS',
      'Rocket Streaming Audio Server', 'RSAS',
      'Stereo Tool', 'MaxMind', 'GeoLite',
      'Enviar Configuração do Stereo Tool',
      'Upload Stereo Tool Configuration',
      'Arquivo Fallback Personalizado', 'Custom Fallback File',
      'Arquivo de Fallback Personalizado',
      // Web Hooks removidos do painel e da lógica:
      'Web Hooks', 'Webhooks'
    ];
    function ehTerceiro(txt) {
      txt = (txt || '').trim();
      for (var i = 0; i < terceiros.length; i++) {
        if (txt.indexOf(terceiros[i]) !== -1) return true;
      }
      return false;
    }
    // Item de menu (link) com esse texto: esconde o item inteiro.
    document.querySelectorAll('a').forEach(function (el) {
      if (ehTerceiro(el.textContent)) {
        var item = el.closest('li') || el;
        if (item.style.display !== 'none') item.style.display = 'none';
      }
    });
    // Título de card/seção com esse texto: esconde o card/seção pai.
    document.querySelectorAll(
      'h1,h2,h3,h4,h5,h6,.card-title,.section-title,legend'
    ).forEach(function (el) {
      if (!ehTerceiro(el.textContent)) return;
      var caixa = el.closest('.card, fieldset, section') ||
                  el.parentElement;
      if (caixa && caixa.style.display !== 'none') {
        caixa.style.display = 'none';
      }
    });
  }

  var obs = new MutationObserver(function () { esconder(); });
  function iniciar() {
    esconder();
    if (document.body) {
      obs.observe(document.body, { childList: true, subtree: true });
    }
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', iniciar);
  } else {
    iniciar();
  }
})();

// ---------- 2FA: senha atual no setup/desativar (2.0.108) ----------
// O backend exige a senha atual para configurar/trocar/desativar o
// 2FA (e o código atual se já houver 2FA), mas o modal Vue oficial
// manda o PUT de setup e o DELETE sem corpo. Aqui pedimos a senha
// numa janelinha própria e injetamos no corpo da requisição do
// próprio modal — o QR e o código de confirmação continuam sendo
// os da tela oficial. Nada é enfraquecido: sem senha certa o
// backend recusa, e o 2FA só liga com o código novo confirmado.
(function () {
  var fetchOriginal = window.fetch ? window.fetch.bind(window) : null;
  var URL_2FA = '/api/frontend/account/two-factor';
  var guardado = null; // {password, current_code, ate} p/ o PUT do modal
  var liberado = null; // botão liberado p/ o clique de verdade

  function ehUrl2fa(url) {
    try {
      return new URL(url, location.origin).pathname
        .replace(/\/$/, '').endsWith(URL_2FA);
    } catch (e) { return false; }
  }
  function corpoObj(corpo) {
    if (!corpo) return {};
    if (typeof corpo === 'string') {
      try { return JSON.parse(corpo) || {}; } catch (e) { return {}; }
    }
    return {};
  }
  function pegarGuardado() {
    if (guardado && Date.now() < guardado.ate) {
      var g = guardado; guardado = null;
      return { password: g.password, current_code: g.current_code };
    }
    guardado = null; return null;
  }

  // Janelinha de senha (+ código atual quando precisa).
  // validar(creds) -> Promise<string|null>: texto de erro ou null.
  // Resolve com as credenciais, ou null se cancelar.
  function pedirSenha(opts) {
    return new Promise(function (resolve) {
      var ov = document.createElement('div');
      ov.id = 'troco-2fa-senha-overlay';
      ov.style.cssText = 'position:fixed;inset:0;z-index:2000;' +
        'background:rgba(0,0,0,.65);display:flex;align-items:center;' +
        'justify-content:center;padding:16px';
      var campoCodigo = opts.precisaCodigo ?
        '<label style="display:block;margin:12px 0 4px;font-size:14px">' +
        'Código atual do autenticador</label>' +
        '<input id="troco-2fa-codigo" inputmode="numeric" ' +
        'autocomplete="one-time-code" maxlength="6" ' +
        'style="width:100%;box-sizing:border-box;padding:10px;' +
        'border-radius:8px;border:1px solid #374151;background:#0b1220;' +
        'color:#f5f5f5;font-size:16px">' : '';
      ov.innerHTML =
        '<div style="background:#111827;color:#f5f5f5;border:1px solid ' +
        '#374151;border-radius:12px;padding:20px;max-width:400px;' +
        'width:100%;box-shadow:0 10px 40px rgba(0,0,0,.5)">' +
        '<h3 style="margin:0 0 8px;font-size:18px">' + opts.titulo + '</h3>' +
        '<p style="margin:0;color:#9ca3af;font-size:14px;line-height:1.5">' +
        opts.texto + '</p>' +
        '<label style="display:block;margin:14px 0 4px;font-size:14px">' +
        'Senha atual</label>' +
        '<input id="troco-2fa-senha" type="password" ' +
        'autocomplete="current-password" style="width:100%;' +
        'box-sizing:border-box;padding:10px;border-radius:8px;' +
        'border:1px solid #374151;background:#0b1220;color:#f5f5f5;' +
        'font-size:16px">' + campoCodigo +
        '<p id="troco-2fa-erro" style="display:none;color:#f87171;' +
        'font-size:14px;margin:10px 0 0"></p>' +
        '<div style="display:flex;gap:10px;margin-top:18px;' +
        'justify-content:flex-end">' +
        '<button id="troco-2fa-cancelar" type="button" style="padding:' +
        '9px 16px;border-radius:8px;border:1px solid #374151;' +
        'background:transparent;color:#f5f5f5;cursor:pointer">' +
        'Cancelar</button>' +
        '<button id="troco-2fa-ok" type="button" style="padding:9px ' +
        '16px;border-radius:8px;border:none;background:#f97316;' +
        'color:#fff;font-weight:700;cursor:pointer">Continuar</button>' +
        '</div></div>';
      document.body.appendChild(ov);
      var inpSenha = ov.querySelector('#troco-2fa-senha');
      var erro = ov.querySelector('#troco-2fa-erro');
      var btnOk = ov.querySelector('#troco-2fa-ok');
      inpSenha.focus();
      function fechar(valor) {
        document.removeEventListener('keydown', tecla, true);
        ov.remove();
        resolve(valor);
      }
      function mostrarErro(msg) {
        erro.textContent = msg;
        erro.style.display = 'block';
        btnOk.disabled = false;
        btnOk.textContent = 'Continuar';
      }
      function confirmar() {
        var inpCodigo = ov.querySelector('#troco-2fa-codigo');
        var creds = {
          password: inpSenha.value,
          current_code: inpCodigo ? inpCodigo.value.trim() : ''
        };
        if (!creds.password) {
          mostrarErro('Informe a senha atual.'); inpSenha.focus(); return;
        }
        if (opts.precisaCodigo && !creds.current_code) {
          mostrarErro('Informe o código atual do autenticador.');
          if (inpCodigo) inpCodigo.focus();
          return;
        }
        if (!opts.validar) { fechar(creds); return; }
        btnOk.disabled = true;
        btnOk.textContent = 'Verificando...';
        erro.style.display = 'none';
        opts.validar(creds).then(function (msgErro) {
          if (!msgErro) { fechar(creds); return; }
          // Backend pediu o código atual e o campo não estava na
          // tela: mostra o campo e pede de novo, sem fechar.
          if (!ov.querySelector('#troco-2fa-codigo') &&
              /código atual/i.test(msgErro)) {
            var rotulo = document.createElement('label');
            rotulo.style.cssText = 'display:block;margin:12px 0 4px;' +
              'font-size:14px';
            rotulo.textContent = 'Código atual do autenticador';
            var inp = document.createElement('input');
            inp.id = 'troco-2fa-codigo';
            inp.inputMode = 'numeric';
            inp.autocomplete = 'one-time-code';
            inp.maxLength = 6;
            inp.style.cssText = 'width:100%;box-sizing:border-box;' +
              'padding:10px;border-radius:8px;border:1px solid #374151;' +
              'background:#0b1220;color:#f5f5f5;font-size:16px';
            erro.parentNode.insertBefore(rotulo, erro);
            erro.parentNode.insertBefore(inp, erro);
            opts.precisaCodigo = true;
            mostrarErro(msgErro);
            inp.focus();
            return;
          }
          mostrarErro(msgErro);
          inpSenha.select();
        }).catch(function () {
          mostrarErro('Não foi possível verificar agora. Tente de novo.');
        });
      }
      function tecla(ev) {
        if (ev.key === 'Escape') { ev.preventDefault(); fechar(null); }
        if (ev.key === 'Enter' && ov.contains(document.activeElement)) {
          ev.preventDefault(); confirmar();
        }
      }
      document.addEventListener('keydown', tecla, true);
      ov.querySelector('#troco-2fa-cancelar')
        .addEventListener('click', function () { fechar(null); });
      btnOk.addEventListener('click', confirmar);
      ov.addEventListener('click', function (ev) {
        if (ev.target === ov) fechar(null);
      });
    });
  }

  // Valida chamando o próprio setup: se a senha/código estiverem
  // certos, gera um segredo pendente (o PUT do modal gera outro e
  // o QR mostrado é o desse outro — continua consistente).
  function validarSetup(creds) {
    if (!fetchOriginal) return Promise.resolve(null);
    return fetchOriginal(URL_2FA, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(creds)
    }).then(function (r) {
      if (r.ok) return null;
      return r.json().catch(function () { return {}; })
        .then(function (j) {
          return (j && j.detail) || 'Senha atual incorreta.';
        });
    });
  }
  function jaTem2fa() {
    if (!fetchOriginal) return Promise.resolve(false);
    return fetchOriginal(URL_2FA).then(function (r) {
      return r.ok ? r.json() : {};
    }).then(function (j) {
      return !!(j && j.two_factor_enabled);
    }).catch(function () { return false; });
  }
  function pedirParaSetup() {
    return jaTem2fa().then(function (tem) {
      return pedirSenha({
        titulo: 'Habilitar autenticação em dois fatores',
        texto: 'Para configurar o 2FA, confirme a senha atual' +
          (tem ? ' e o código atual do autenticador' : '') +
          '. Depois a tela mostra o QR Code e pede o código novo ' +
          'para confirmar.',
        precisaCodigo: tem,
        validar: validarSetup
      });
    });
  }
  function pedirParaDesativar() {
    return pedirSenha({
      titulo: 'Desativar autenticação de dois fatores',
      texto: 'Para desativar o 2FA, confirme a senha atual.',
      precisaCodigo: false,
      validar: null
    });
  }

  // Clique em "Habilitar...": pede a senha antes de o modal abrir,
  // guarda p/ injetar no PUT de setup e clica de verdade.
  var ROTULOS_HABILITAR = [
    'Habilitar autenticação em dois fatores',
    'Enable Two-Factor'
  ];
  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest ? ev.target.closest('button') : null;
    if (!btn || btn === liberado) return;
    if (ROTULOS_HABILITAR.indexOf((btn.textContent || '').trim()) === -1) {
      return;
    }
    ev.preventDefault();
    ev.stopPropagation();
    pedirParaSetup().then(function (creds) {
      if (!creds) return;
      guardado = {
        password: creds.password,
        current_code: creds.current_code,
        ate: Date.now() + 120000
      };
      liberado = btn;
      btn.click();
      setTimeout(function () { liberado = null; }, 0);
    });
  }, true);

  // Injeção na requisição do modal (axios usa XMLHttpRequest).
  var openOriginal = XMLHttpRequest.prototype.open;
  var sendOriginal = XMLHttpRequest.prototype.send;
  var headerOriginal = XMLHttpRequest.prototype.setRequestHeader;
  XMLHttpRequest.prototype.open = function (metodo, url) {
    this._troco2fa = { metodo: String(metodo || '').toUpperCase(), url: url };
    return openOriginal.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (nome, valor) {
    if (this._troco2fa && /^content-type$/i.test(nome)) {
      this._troco2fa.temContentType = true;
    }
    return headerOriginal.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (corpo) {
    var info = this._troco2fa;
    var xhr = this;
    if (!info || !ehUrl2fa(info.url)) {
      return sendOriginal.apply(this, arguments);
    }
    var dados = corpoObj(corpo);
    var ehSetup = info.metodo === 'PUT' && !dados.secret &&
      !dados.otp && !dados.code && !dados.password;
    var ehDesativar = info.metodo === 'DELETE' && !dados.password;
    if (!ehSetup && !ehDesativar) {
      return sendOriginal.apply(this, arguments);
    }
    var creds = pegarGuardado();
    var enviar = function (c) {
      if (!info.temContentType) {
        try {
          headerOriginal.call(xhr, 'Content-Type', 'application/json');
        } catch (e) { /* segue sem header */ }
      }
      // Cancelou na janelinha: manda sem senha e o backend recusa
      // (401), fechando o modal do jeito oficial.
      sendOriginal.call(xhr, JSON.stringify(c || {}));
    };
    if (creds) { enviar(creds); return; }
    (ehSetup ? pedirParaSetup() : pedirParaDesativar()).then(enviar);
  };

  // Mesmo cuidado se algum caminho usar fetch em vez de XHR.
  if (fetchOriginal) {
    window.fetch = function (entrada, init) {
      var url = typeof entrada === 'string' ? entrada
        : (entrada && entrada.url) || '';
      var metodo = String((init && init.method) ||
        (entrada && entrada.method) || 'GET').toUpperCase();
      var dados = corpoObj(init && init.body);
      var ehSetup = metodo === 'PUT' && ehUrl2fa(url) && !dados.secret &&
        !dados.otp && !dados.code && !dados.password;
      var ehDesativar = metodo === 'DELETE' && ehUrl2fa(url) &&
        !dados.password;
      if (!ehSetup && !ehDesativar) {
        return fetchOriginal.apply(window, arguments);
      }
      var creds = pegarGuardado();
      var seguir = function (c) {
        if (!c) return Promise.reject(new Error('Cancelado'));
        var novoInit = Object.assign({}, init, {
          method: metodo,
          headers: Object.assign(
            { 'Content-Type': 'application/json' },
            (init && init.headers) || {}),
          body: JSON.stringify(c)
        });
        return fetchOriginal.call(window, url, novoInit);
      };
      if (creds) return seguir(creds);
      return (ehSetup ? pedirParaSetup() : pedirParaDesativar())
        .then(seguir);
    };
  }
})();
// Toast/pop-up de sucesso cortado no topo: desce e garante espaço.
(function(){var s=document.createElement('style');s.textContent='.toast-container,.toasts{top:70px!important;z-index:9999!important}.toast{margin-top:8px!important}';document.head.appendChild(s);})();

// Opção de atualização automática na aba Atualizar.
(function () {
  function inject() {
    if (!/\/admin\/updates/.test(location.pathname)) return;
    if (document.getElementById('troco-auto-update')) return;
    var anchor = document.querySelector('.row-of-cards');
    if (!anchor) return;
    var box = document.createElement('div');
    box.id = 'troco-auto-update';
    box.className = 'card mt-3';
    box.innerHTML = '<div class="card-body">' +
      '<div class="form-check form-switch">' +
      '<input class="form-check-input" type="checkbox" id="troco-auto-update-check">' +
      '<label class="form-check-label" for="troco-auto-update-check">' +
      'Atualização automática</label></div>' +
      '<p class="card-text text-muted">Uma vez por dia, se houver ' +
      'versão nova, o painel atualiza sozinho e reinicia.</p>' +
      '<div class="form-check"><input class="form-check-input" type="radio" ' +
      'name="troco-update-channel" id="troco-channel-stable" value="stable">' +
      '<label class="form-check-label" for="troco-channel-stable">' +
      'Release publicada <span class="text-muted" id="troco-release-version"></span></label></div>' +
      '<div class="form-check"><input class="form-check-input" type="radio" ' +
      'name="troco-update-channel" id="troco-channel-rolling" value="rolling">' +
      '<label class="form-check-label" for="troco-channel-rolling">' +
      'Versão atual do GitHub <span class="text-muted" id="troco-main-version"></span></label></div>' +
      '<p class="card-text text-muted mb-0 mt-2">Você escolhe: a release ' +
      'é a versão fechada; a atual é a mais nova do GitHub, com as ' +
      'correções recentes, mas pode ter bugs por ainda não ser a ' +
      'release fechada.</p></div>';
    anchor.parentNode.insertBefore(box, anchor.nextSibling);
    var check = box.querySelector('#troco-auto-update-check');
    fetch('/api/admin/settings/general', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (s) {
        check.checked = !!(s && s.auto_update);
        var ch = (s && s.release_channel) || 'stable';
        var radio = box.querySelector('#troco-channel-' + ch);
        if (radio) radio.checked = true;
      })
      .catch(function () {});
    fetch('/api/admin/updates', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (u) {
        if (u && u.release_version) {
          box.querySelector('#troco-release-version').textContent =
            '(' + u.release_version + ')';
        }
        if (u && u.main_version) {
          box.querySelector('#troco-main-version').textContent =
            '(' + u.main_version + ')';
        }
      })
      .catch(function () {});
    box.querySelectorAll('input[name="troco-update-channel"]')
      .forEach(function (radio) {
        radio.addEventListener('change', function () {
          fetch('/api/admin/settings', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ release_channel: radio.value })
          }).then(function () { location.reload(); })
            .catch(function () {});
        });
      });
    check.addEventListener('change', function () {
      fetch('/api/admin/settings', {
        method: 'PUT', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ auto_update: check.checked })
      }).catch(function () {});
    });
  }
  new MutationObserver(inject).observe(document.documentElement,
    { childList: true, subtree: true });
  inject();
})();
