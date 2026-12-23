# Changelog do DecisionsAI

## O que é o DecisionsAI?

O DecisionsAI é um centro de comando gratuito, de código aberto e local-first para suas ferramentas de IA, agentes de código e tarefas no desktop. Controle tudo por voz na sua mesa ou ao vivo pelo celular.

**Fale e Veja**: Converse com seu assistente flutuante de desktop, dite em qualquer aplicativo ou ative o Basejump Live para ter um copiloto de tela em tempo real com OCR local e sobreposições de alto contraste.

**Construa e Entregue**: Planeje projetos, gerencie tickets e quadros, rode seus agentes de código lado a lado com memória local compartilhada e revisões de diff, ou edite vídeos de IA a 60fps no Cutroom.

**Controle de Qualquer Lugar**: Pareie o Telegram para visualizar e controlar seu computador ao vivo via WebRTC, aprovar ações sensíveis diretamente na conversa e orientar execuções de código ativas pelo celular.

### Primeiros passos

- [Instale o DecisionsAI](https://github.com/tensology/decisionsai#install) e abra o Oracle flutuante, Agentes ou Desenvolvimento.
- Conecte modelos locais, provedores na nuvem ou ferramentas de código em **Configurações**.
- Segure `Option + Command` no macOS para falar com o DecisionsAI, ou `Control + Command` para ditar em qualquer aplicativo.
- Vincule o Telegram em **Configurações -> Avançado** e envie `remote` para o seu bot para ter controle móvel ao vivo.

## [2.10.1] - 2026-12-23

### Novo Recurso
- **Basejump Live (Copiloto de Tela e Voz em Tempo Real)**: Ative o Basejump Live no menu do Oracle para ter um copiloto que enxerga sua tela e conversa com você ao vivo. O OCR local no Apple Neural Engine lê o texto da tela em menos de 5ms, combinado com segmentação via Acessibilidade do macOS e verificação antes de clicar.
- **Cursor Green-Ring em Segundo Plano, Sobreposições e Roteamento de Voz ao Vivo**: O Basejump Live usa seu próprio cursor de anel verde sem sequestrar seu mouse, desenha sobreposições de alto contraste e diagramas Mermaid ao vivo, descarta quadros ociosos para economizar recursos, trata reflexos de voz localmente, permite trocar de voz ao vivo e fala um resumo de tempo e custo ao parar.
- **Suporte Multilíngue (Inglês, Espanhol, Francês e Árabe com RTL)**: Adicionada internacionalização em todo o DecisionsAI (interface web, prompts dos agentes e reconhecimento de fala), no aplicativo Remote e no site, incluindo layout da direita para a esquerda em árabe e inversão configurável do lado dos controles no Remote (`left`/`right`).
- **Ranking de LLMs ao Vivo, Gráficos Custo vs. Qualidade e Catálogo Kie.ai**: O Leaderboard foi atualizado com gráficos de Pareto Custo vs. Qualidade, 4 gráficos comparativos ao vivo, guias de Melhor por Caso de Uso e padrões mais inteligentes (Parakeet v3 para fala, modelos com visão para uso do computador). Busca dinamicamente todos os 272 modelos da Kie.ai conectados às ferramentas de imagem e vídeo.
- **Iniciativa Mais Inteligente e Pesquisa Silenciosa em Segundo Plano**: Adicionadas pesquisas silenciosas em segundo plano e atualizações de chegada em Configurações -> Iniciativa, movido o feed do assistente para baixo das verificações de Segurança e adicionadas retenções de tickets no scanner de trabalho para que itens recebidos aguardem revisão de forma organizada.
- **Aba Unificada de Servidores MCP e Configurações Padronizadas**: Servidores MCP foram movidos para uma aba própria, Fornecedores de Terceiros e Ferramentas de Agente foram limpos, e os modais de Configurações, MCP e download do Ollama foram padronizados na biblioteca compartilhada de componentes `DecisionsUI`.
- **Introdução Inicial Combinada com Preferência para Pular**: As aberturas da Tensology e do DecisionsAI foram unidas em um único clipe inicial com um botão de fechar exibido ao passar o mouse, que pergunta se deve continuar reproduzindo a introdução da próxima vez e salva sua escolha.

### Corrigido
- **Isolamento de Provedores e Modelos em Configurações -> LLMs**: Corrigido o vazamento de listas de modelos entre provedores, adicionados metadados precisos de modalidade e preços em OpenAI, Anthropic, Groq, NVIDIA, Kilo e Gemini, ferramentas de mídia da Kie.ai condicionadas a uma chave ativa e bloqueado o comportamento em que atualizações de configuração de ferramentas assumiam o agente ativo.
- **Completude de Voz no Telegram e Recarregamento do Remote**: Corrigida a completude das respostas por voz no Telegram e adicionado recarregamento ao vivo confiável para o aplicativo Remote.
- **Travamento na Captura de Tela Multi-Monitor**: Corrigido um travamento de inicialização do Qt fora da thread principal durante a captura de múltiplas telas (`capture_all_screens`).
- **Flash de Renderização no Calendário e Rotas Sem Chat**: Eliminado o flash de primeira pintura do compositor de thread ao abrir o Calendário e outras telas de Desenvolvimento sem chat.
- **Fornecedores de Terceiros e Logotipos de Provedores**: Corrigido o tratamento da chave de API da Kilo e ajustados os logotipos da Groq e do Grok Build nas Configurações.

## [2.10.0] - 2026-12-16

### Novo Recurso
- **Instalação Mais Leve e Reconhecimento de Fala Local Integrado**: A instalação padrão agora traz apenas os pacotes essenciais, com pacotes opcionais baixados sob demanda. Adicionado reconhecimento de fala local sem chave de API (Parakeet, Canary e Whisper) rodando de forma privada na sua máquina.
- **Configuração Guiada na Primeira Execução e Diagnóstico de Saúde**: Adicionado um fluxo de integração em 4 etapas que detecta ferramentas locais automaticamente e recomenda modelos locais gratuitos do Ollama prontos para uso. Adicionado `python -m distr.core.doctor` para verificar fala, modelos, permissões e memória sem expor chaves.
- **Resposta de Voz Mais Rápida e Tratamento de Ruído**: Comandos de voz comuns agora reagem instantaneamente sem esperar pela nuvem. A filtragem de ruído de fundo lida com barulho constante do ambiente, a transcrição antecipada começa durante pausas e o push-to-talk pré-aquece seu modelo com antecedência.
- **Segurança no Desktop, Mascaramento de Privacidade e Parada Instantânea**: Adicionadas verificações de segurança em camadas antes de ações sensíveis, mascaramento automático de janelas privadas durante a captura de tela e um atalho de emergência com duplo Escape para interromper qualquer execução no desktop imediatamente.
- **Atualização do Estúdio de Vídeo Cutroom**: Cutroom reconstruído para edição na linha do tempo a 60fps com atalhos `J`/`K`/`L`, formas de onda, narrações, transcrição automática, exportação WYSIWYG com legendas e nivelamento de volume, sobreposições 3D do Blender e edições de vídeo assistidas por agentes.

### Corrigido
- **Integrações com Agentes de Código e CLIs**: Melhorada a compatibilidade entre Pi, Codex, Hermes, OpenCode, Cline, Antigravity e Warp para que sessões iniciem sem falhas de flags quebradas ou caminhos ausentes.
- **Modelos Atualizados, Visão, Voz e Rastreamento de Custos**: Atualizados padrões descontinuados em OpenAI, Anthropic, Gemini, Groq e OpenRouter. Corrigidos casos extremos de streaming de visão e voz (AssemblyAI, Fish Audio, KiloCode) e atualizadas as tarifas de custo dos provedores.

## [2.9.8] - 2026-12-05

### Adicionado
- **Card de Visão Geral Fixo, Checklist de Etapas ao Vivo e Divisão de Tarefas**: Substituído o banner superior de pílulas da thread por um card flutuante de Visão Geral à direita (`Review +N -N`, Arquivos, Terminal, Plugins, Subagentes, Tarefas, Artefatos). Adicionado um checklist de Etapas ao vivo conectado a `update_steps` e sincronização de planos via CLI.
- **Gaveta de Visualizador de Diff na Thread**: Clique em qualquer arquivo alterado na tabela de trabalho ou no card de Visão Geral de uma thread para abrir um visualizador de diff lateral com modos Unificado e Dividido, navegação entre arquivos e suporte a cópia.
- **Editor Visual de Planos Estilo Photoshop**: Atualizado o modal de Plano Visual para um editor em camadas com ferramentas flutuantes, redimensionamento de tela, cores, desfazer/refazer, painel de camadas e exportação em PNG/PSD.
- **Controles Nativos de Música e Máquina no macOS**: Adicionada reprodução via AppleScript para Spotify e Apple Music, controle exato de volume em porcentagem e `machine_control` (brilho, modo escuro, bateria, Wi-Fi, Bluetooth, controles de aplicativos, bloquear/suspender e análise de disco somente leitura).
- **Monitor Proativo de Valor e Higiene**: Adicionadas verificações em segundo plano somente leitura para quedas de sites, limpeza de Downloads antigos (sempre condicionada a confirmação) e automações com falha, com horário de silêncio e uma aba interativa **Desenvolvimento -> Entrada -> Proativo**.
- **Framework de Avaliação Battlefield e Portão de Confiança Pré-Lançamento**: Adicionadas suítes de avaliação determinísticas em sandbox e com LLM ao vivo (`scripts/battlefield_eval.py`) cobrindo 134 ferramentas ativas com zero schemas aposentados ou vazios, além de um coletor de falhas do histórico recente.
- **Substituição do Nome do Proprietário e Temas Sazonais**: Adicionada uma opção configurável de nome de exibição do proprietário nas Configurações e aprimorados os temas sazonais do compositor.
- **Planejamento Baseado em Arquivos (`<project>/planning/`)**: Adicionado armazenamento em disco para `sitemap.json`, `pages/*.wire` e `tickets/*.md`, com botões Buscar Sitemap, Limpar e Importação de Tickets Markdown com deduplicação.
- **Diff de Sitemap, Portão de Design e Watchdog de Projeto**: Adicionadas bordas de diff amarela/verde no sitemap, regras determinísticas de conformidade de design, construção de tickets com escopo definido e um watchdog Kanban de 3 por vez (`Backlog -> Em andamento -> QA`).
- **Kanban "Arquivar tudo" e Melhorias em Relatórios**: Adicionado o botão Arquivar tudo nas colunas Concluído. Relatórios aprimorados com cache SWR, coletores de sessão do Claude Code e Antigravity, blocos de calendário com arrastar para mover/redimensionar, controles de zoom e reconciliação de apontamentos de horas da Tensology.
- **Remote WebRTC e Roteamento de Microfone Virtual**: Ajustada a resolução padrão do WebRTC (1920x1200 @ 15 FPS) para menor uso de CPU e upload, adicionada a opção **Ativar transmissão de som** e conectada a troca automática de microfone virtual no macOS para push-to-talk remoto.

### Corrigido
- **Filtro de Silêncio do Whisper e Normalização de Travessões**: Filtradas alucinações de silêncio do Whisper (`"Thanks for watching."`, `"Subtitles by..."`) sem descartar comandos curtos reais. Normalizados travessões Unicode em streams ao vivo, chats persistidos, TTS e mensagens enviadas no Telegram.
- **Confiabilidade de Execução, Recuperação Anti-Travamento e Limitação de Parâmetros**: Interrupções de voz agora são classificadas corretamente como `turn_cancelled` em vez de execuções com falha. Temporizadores de progresso são renovados após ferramentas longas, argumentos numéricos Pydantic fora da faixa são limitados e bloqueios de escrita obsoletos expiram após 30 minutos.
- **Eliminados 12 Bloqueadores Falsos Positivos de Ferramentas e Adicionadas Aprovações Inline**: Corrigidos travamentos falsos em restrições de escopo, pedidos com múltiplos itens, expressões informais com `"no"` e novos rascunhos de e-mail. Adicionados botões inline Aprovar/Negar de 90s no Telegram e cobertura isolada completa de testes para todas as 134 ferramentas.
- **Interrompido o Sequestro por Fala Reflexiva e Corrigido Threading no Gmail**: Impedido que reflexões pessoais, hipóteses e negações acionassem ferramentas automaticamente. Corrigido o encadeamento de respostas em `draft_email` logo na primeira tentativa e removido um deadlock pós-reinicialização em consultas de e-mail.
- **Eliminados Turnos Vazios Silenciosos e Alucinações de Ação**: Adicionadas tentativas limitadas com fallback honesto quando o LLM retorna vazio, adicionada proteção contra alegação de ação sem uso de ferramenta entre provedores e removidos banners brutos de erro interno antes da entrega no Telegram.
- **Removidas Ferramentas Legadas Aposentadas e Reparados Schemas de Ferramentas**: Removidas 13 ferramentas legadas de fluxo de trabalho aposentadas, reparadas todas as 23 ferramentas com parâmetros que emitiam schemas vazios e limpos os endpoints da API `/docs/` para `/api/agents` e `/api/development`.
- **Polimento em Voz, Remote e Relatórios**: Reforçado o pré-aquecimento do push-to-talk, ampliada a tolerância de pausa no modo contínuo para 1,5s, filtrado o grupo de Automações na barra lateral e refinados os modais de Apontamento de Horas em Relatórios (aplicando um piso mínimo de 18 minutos por bloco).

## [2.9.7] - 2026-12-03

### Adicionado

- **Visualizações ao vivo no Player.** O visualizador reage ao áudio enquanto o DecisionsAI fala. Clique nele para alternar entre os estilos. Para ativar ou desativar em uma skin, abra essa skin em **Preferências → Skins** e use a chave **Reprodutor de voz**.
- Adicionada a chave **Cancelamento de Eco (AEC)** abaixo de **Modo Mãos Livres** nos menus do Oracle e da bandeja do sistema. A chave sobrescreve o modo de escuta atual.
- **[MailShot](https://github.com/tensology/mailshot)** é um aplicativo de webmail estilo Gmail que você pode rodar no seu próprio servidor. Ele sincroniza e-mails recebidos de uma caixa IMAP, envia via SMTP e oferece uma interface no navegador para ler, redigir, pesquisar e organizar mensagens. Com o conector do DecisionsAI, você pode buscar e-mails, ler mensagens ou conversas inteiras, baixar anexos, criar e listar rascunhos, enviar com sua aprovação e excluir mensagens.
- O Desenvolvimento pode preparar uma nova validação para um ticket legado quando sua evidência original estiver ausente e vincular revisores à thread de execução.

### Alterado

- Novas instalações iniciam com o Oracle em 100 px e a largura do reprodutor de voz definida como 2,4 vezes o tamanho do Oracle. A proporção começa travada para que o reprodutor acompanhe a escala do Oracle.
- No macOS, alternar para push-to-talk seleciona o áudio padrão. Alternar para o modo contínuo seleciona o processamento de voz da Apple. Tanto a captura do microfone quanto a reprodução no alto-falante alternam ao vivo, inclusive durante uma resposta falada.
- O despacho de tickets verifica o backend e o modelo selecionados em relação à qualificação de execução salva antes de iniciar o trabalho. A validação e o encerramento do fluxo preservam as evidências do ticket em revisão.

### Corrigido

- Iniciar a conversão de texto para fala mantém o caminho de áudio atual selecionado. O desktop também transmite respostas do Fish Audio com tratamento aprimorado de frases.
- Pedidos de exclusão de e-mail agora usam o conector de e-mail, e erros do MailShot são exibidos ao usuário.
- Acompanhamentos recebidos permanecem anexados à thread do ticket proprietário, e fluxos concluídos atualizam o histórico da automação vinculada.
- Agendamentos de automações ficaram mais fáceis de editar em telas estreitas.

## [2.9.6] - 2026-11-24

### Novos Recursos

- **Desktop remoto via WebRTC.** A visualização Computador transmite por WebRTC por padrão. O layout redesenhado dá mais espaço à transmissão da área de trabalho, mantendo os controles do teclado ocultos até serem necessários. Botões de monitor alternam entre telas, e **Todas as telas** as combina em uma única área de trabalho.
- **Respostas de voz em streaming no Remote.** Fish Audio, OpenAI e ElevenLabs transmitem áudio durante a síntese. O Kokoro transmite uma frase por vez. O Remote reproduz PCM conforme chega e mantém Ogg como fallback. ([Alteração de streaming de áudio](https://github.com/tensology/decisionsai/commit/b5493b4c166c84221865b49887da13fda554437e))
- **Designer visual de páginas.** O Planejamento pode escanear um projeto existente em um mapa de páginas, gerar estênceis editáveis a partir das páginas renderizadas e pré-visualizar alterações em tamanhos de desktop e celular. O designer inclui desfazer, refazer e exclusão de páginas.
- **Desenvolvimento orientado a tickets.** Trabalhos de código aprovados rodam na thread vinculada ao ticket. Mover um ticket para **Em andamento** inicia o cronômetro, e movê-lo para **QA** pausa. Revisores podem devolver o trabalho para **Em andamento** ou marcá-lo como **Concluído**.

### Adicionado

- Adicionadas skills compartilhadas para renovar interfaces genéricas, extrair tokens de design de sites de referência e testar fluxos renderizados com Playwright CLI. A skill de UI/UX direciona os agentes para o especialista adequado ao pedido.
- Adicionada entrada por toque estilo trackpad na visualização Computador do Remote. Toque duplo dá clique duplo, toque com dois dedos dá clique direito, deslizar com dois dedos faz rolagem e pinça aplica zoom. Pressione e segure para arrastar.
- Adicionada uma biblioteca de Planejamento para widgets, layouts e templates reutilizáveis. Os planos são salvos na pasta de planejamento do projeto.
- Adicionadas renderizações de teste que gravam fora do projeto e pré-visualizações de tickets de construção para agentes. Os estênceis preservam colunas, espaçamentos, componentes herdados e vínculos entre controles e lógica da aplicação.
- Adicionado suporte para criar múltiplos tickets a partir de uma única conversa mantendo os vínculos com o quadro e a thread de Desenvolvimento.
- Adicionada retomada de fluxo de trabalho na revisão de Desenvolvimento. Atividade de ferramentas, arquivos alterados e avisos permanecem na thread original.
- Adicionadas aprovações específicas por ticket para alterações de código solicitadas no chat. Cartões de aprovação estão disponíveis no desktop, no Telegram e no Remote. Investigações distinguem entre edições locais e acesso somente leitura à produção.
- Adicionada triagem de caixa de entrada que preserva mensagens originais e anexos e elabora um plano de correção e resposta para revisão. Correções compatíveis podem ser testadas em uma cópia e verificadas após aprovação. Rascunhos de resposta aceitam feedback digitado ou falado.
- Adicionadas configurações por chat de agente, modelo, voz e skin do Oracle, com seleção de agente para grupos de chat.
- Adicionado cancelamento de eco e suporte para interromper respostas faladas durante conversas contínuas por voz em configurações compatíveis.
- Adicionadas animações da Hayley e uma skin de Lhama com fones de ouvido.
- Hub de memória local compartilhada: MemPalace fixado na versão 3.11.0, com um único LaunchAgent `mempalace serve` apenas em loopback (porta 8766, token 0600). O adaptador de memória do Decisions agora passa pelo hub via MCP/HTTP, com fallback para diário local, e nunca abre o Chroma enquanto o hub estiver ativo.
- `distr.core.mempalace.installer` (instalar/desinstalar/status) e a inicialização de primeira execução (`firstrun.maybe_bootstrap`). O `installer/install.sh` executa isso por padrão.
- Integração de harnesses para Claude Code, Codex, Cursor, Kilo (encaminhador stdio) e Pi (skill). Aplica-se apenas a harnesses instalados, faz backup das configurações, é idempotente e removível.
- Captura de frustração (Laya com fallback por regex e ocultação de dados ativada por padrão) e revisão noturna a cada duas noites que enfileira propostas para aprovação e nunca as aplica automaticamente. Ordem de revisores: codex, depois claude, depois LLM do Decisions (OpenRouter `minimax/minimax-m3.1-flash`, seguido do gratuito `thinkingmachines/inkling-small:free`).
- Chaves de desativação: a configuração `frustration_capture`, `DECISIONS_FRUSTRATION_CAPTURE`, `DECISIONS_MEMPALACE_HUB` e `DECISIONS_MEMPALACE_HARNESS_WIRING`.
- No modo de depuração para desenvolvedores, uma autoavaliação diária pode sinalizar problemas recorrentes da atividade recente e sugerir melhorias para revisão. Ela não edita arquivos do projeto.
- O orquestrador pode monitorar o MailShot para problemas de clientes (por exemplo, uma tarifa errada em fatura), abrir uma proposta no Telegram e em Entrada com um plano de correção e um rascunho de resposta e aguardar aprovação antes de qualquer gravação. Ele não envia e-mails ao cliente e não aplica a tarifa própria da Tensology quando não for a tarifa acordada com o cliente.
- O Planejamento pode transformar o blueprint e os estênceis de páginas de um projeto em tickets de Backlog em ordem fixa: primeiro o template base e depois as páginas em ordem de dependência, cada um com o estêncil da página, critérios de aceitação e notas de planejamento.

### Alterado

- Aumentado o limite de captura do WebRTC para 2560 × 1600 e ampliada a faixa de taxa de bits para preservar detalhes em telas de alta resolução. ([Alterações no WebRTC](https://github.com/tensology/decisionsai/commit/a97503d439ff531c91dfff47a74ef545d2adc90c))
- Varreduras de Planejamento ampliadas para reconhecer páginas renderizadas no servidor e rotas React declaradas no código da aplicação. As varreduras pulam bundles gerados e reutilizam o último resultado quando os arquivos do projeto não mudaram.
- Adicionadas miniaturas de páginas e salvamento de posições dos nós no mapa de Planejamento. A aba Dados agora combina arquivos do projeto e o diagrama do banco de dados.
- Expandida a barra lateral de Desenvolvimento para exibir projetos, quadros, fluxos de trabalho e trabalhos ativos com controles de leitura. O Planejamento vincula ao ticket relevante, e o Desenvolvimento sinaliza tickets atrasados.
- Atualizadas execuções de fluxo bloqueadas para buscar contexto ausente, como o caminho de um repositório, e tentar novamente uma vez antes de pedir entrada ao usuário.
- Movido o progresso de tarefas para uma única mensagem atualizável no Telegram e adicionada uma linha de status no Remote.
- Alinhada a faixa de deslizar-para-cancelar do Remote com o botão de voz pressionado, adicionados contadores para Quadros e Entrada e vinculado o botão de voz ao agente da thread ativa.
- Atualizado o reprodutor de leitura em voz alta para permanecer aberto entre respostas, lidar com frases mais longas e ler o conteúdo da área de transferência ou texto selecionado sob demanda.
- Atualizadas as requisições de visão para usar o modelo selecionado e informar quando a entrada de imagem não é suportada. Resultados de busca na web incluem títulos e links de origem.
- O bootstrap do MemPalace prioriza o pacote instalado em relação ao clone de referência. A mineração inicial é pulada enquanto o hub controla o palace.
- O Planejamento pode reutilizar uma sessão local de teste salva para capturar páginas atrás de login e vincular uma página capturada a uma rota com caminho variável.
- Trabalhos iniciados pelo Gmail ou por uma execução de ticket relatam suas etapas durante o andamento: uma mensagem atualizável no Telegram ou uma linha de status no app Remote quando há uma sessão Remote ao vivo aberta. Os cronômetros das threads de Desenvolvimento continuam iniciando com a execução e pausando ao terminar.
- A verificação PMC também bloqueia ferramentas de dump de banco de dados (`pg_dump`, `pg_dumpall`, `mysqldump` e `sqlite3`), além dos comandos anteriores de commit, push, deploy e migrate.

### Corrigido

- Corrigidos links do Jira que mostravam o projeto ou quadro errado e atualizações de quadro que perdiam edições dentro da mesma coluna.
- Corrigidas condições de corrida de aprovação entre Telegram e Entrada. Ambos os canais atualizam a mesma decisão, e uma chave compartilhada de despacho impede que o ticket seja iniciado duas vezes. Sugestões de Iniciativa recusadas e resolvidas permanecem dispensadas.
- Corrigida a verificação de expiração no desktop que impedia que propostas normais de Entrada fossem iniciadas ou combinadas. Ações expiradas de Iniciativa exigem nova aprovação.
- Corrigida a perda de mensagens e cliques de botão no Telegram durante breves desconexões do desktop. O relay os coloca em fila por até 15 minutos e os reproduz ao reconectar. IDs de callback são mantidos entre reinicializações para evitar execução duplicada.
- Corrigido o desaparecimento dos controles de teclado e exibição do Remote quando a transmissão WebRTC reconecta.
- Corrigido o descarte de respostas no Remote durante reconexões do relay. Novas tentativas de entrega preservam a solicitação original para que uma continuação falada retome a mesma execução.
- Corrigido áudio duplicado quando várias páginas do Remote estavam abertas. Apenas a página que fez a solicitação reproduz a resposta.
- Corrigido o chat parecer travado enquanto `message_agent` aguardava outro agente responder. O chat mostra qual agente está respondendo e limpa o status quando a chamada termina. ([Correção de progresso de agente](https://github.com/tensology/decisionsai/commit/7ec850a849c19b4a8feaf6dbd6fe60a0845cb59b))
- Corrigidas execuções de fluxo marcadas como falha enquanto o modelo de fallback configurado ainda estava trabalhando.
- Corrigida a repetição de respostas substituídas no reprodutor de leitura em voz alta.
- Corrigida a falha de reprodução das animações da Hayley no Safari codificando-as como VP9 perfil 0. ([Correção de animação no Safari](https://github.com/tensology/decisionsai/commit/8867ffcdb946066a18c4c46b80cee0196bb783d1))
- Corrigidas chamadas LiteLLM em segundo plano que ignoravam a chave de provedor salva nas Configurações. A verificação inicial solicita configuração quando nenhum provedor utilizável está configurado.

### Segurança

- Bloqueada a leitura de arquivos de credenciais por ferramentas de projeto e ocultados valores de credenciais reconhecidos na saída de ferramentas e chat.
- Substituído o token da URL de atualizações ao vivo por um ticket de fluxo de uso único.
- Restritas as capturas de pré-visualização do Planejamento a requisições `GET` para que renderizar uma página não possa enviar um formulário.

## [2.9.5] - 2026-11-07

### Adicionado

- Empacotado o aplicativo portátil para Apple Silicon como um DMG.
- Adicionada seleção de motor de fala local e voz durante a configuração inicial, ao lado da configuração de provedores na nuvem.
- Adicionadas verificações e instalação de atualizações pelas Configurações para instalações via Git.
- Adicionado acesso independente à CLI do Pi em Desenvolvimento e tornado o recolhimento da barra lateral mais fácil.
- O DMG para Apple Silicon empacota Python e dependências nativas, permitindo rodar o aplicativo sem uma instalação separada de Python. Configurações e downloads são armazenados em Application Support do macOS.
- Adicionados downloads opcionais de fala Vosk e Whisper e um pacote separado de mídia de avatares. Downloads de modelos informam progresso e são verificados antes da ativação.
- Adicionada uma verificação de atualizações em segundo plano para o aplicativo empacotado do macOS. Quando há uma versão estável mais nova disponível, o app oferece um link para a página de download para instalação manual.
- Adicionado seletor de som de notificação e threads compartilhadas de fluxo de trabalho.
- Adicionada uma visualização de propostas em Entrada com abas separadas de Detalhes, Tarefas, Arquivos e Origem.
- Adicionado arrastar para mesclar propostas de Entrada que pertencem ao mesmo projeto.
- Adicionadas janelas de horário cron, regras de notificação e execução somente leitura para Automações agendadas.
- Adicionada Resposta Rápida por e-mail em Entrada e pesquisa somente leitura no Gmail para fluxos agendados.
- Adicionada publicação agendada de um único item de mídia no Status do WhatsApp e relatório separado para execuções simuladas.
- Adicionadas classes gerenciadas de fluxo de trabalho e um roteador de tickets que registra o motivo de ter escolhido um fluxo.

### Alterado

- Tornadas mais confiáveis as interrupções por push-to-talk e evitado o acúmulo de falas enfileiradas atrás de trabalhos mais novos.
- Atualizados os relatórios de fluxo de trabalho para distinguir execuções concluídas de interrompidas e exibir contagens de tokens informadas pela ferramenta de código.
- Armazenadas em cache localmente por 24 horas as fotos de perfil de conversas vinculadas do WhatsApp.
- Armazenada em cache a lista de propostas em Entrada para que atualizações possam renová-la sem limpar a visualização visível.
- Ajustados os layouts de Ações, Snippets e Configurações para telas menores.
- Atualizados contratos de fluxos gerenciados no local durante a inicialização para que fluxos existentes recebam mudanças de fases.

### Corrigido

- Corrigida a busca de personalidade de voz personalizada e mantida a voz configurada ao abrir as configurações do chat.
- Corrigidas novas execuções de fluxo usando links aposentados e marcando etapas como concluídas quando o resultado era inconclusivo.
- Corrigidos travamentos na bandeja do macOS disparados ao iniciar ou parar o push-to-talk e o ditado. Atualizações da bandeja agora rodam no próximo tick do loop de eventos.
- Corrigido o loop de travamento na inicialização do Whisper causado por um caminho incorreto de biblioteca nativa no `pywhispercpp`.
- Corrigida a perda dos primeiros tokens no chat ao vivo, incluindo respostas ditadas. O primeiro token pode criar o balão de resposta, e os eventos usam o ID de conversa assinado pelo navegador.
- Corrigida a interrupção de atualizações do chat ao vivo após uma reconexão de WebSocket. O navegador refaz a assinatura sem precisar atualizar a página.
- Corrigidos tokens de chat aparecendo apenas depois que a aba do navegador ficava ativa. Tokens recebidos não dependem mais de um animation frame para renderizar.
- Corrigidas respostas do Fish Audio tocando rápido demais quando síntese e reprodução aplicavam ambas a velocidade selecionada.
- Corrigida a leitura em voz alta perdendo frases ou enfileirando várias leituras da página Sobre. Parar também funciona sem um chat ativo.
- Corrigidas conversas obsoletas do WhatsApp após reinicialização. Reconectar busca mensagens perdidas, e Entrada associa IDs de conversas vinculadas do WhatsApp com mais confiabilidade.
- Corrigida a detecção lenta de dispositivos bloqueando o agente de voz. Sondagens agora usam cache, aplicam backoff após falhas e atualizam o dispositivo padrão quando ele muda.
- Corrigidas respostas de e-mail usando um ID de thread como endereço do destinatário.
- Corrigidos schemas de ferramentas aninhados rejeitados por provedores estritos como o Gemini.
- Limitado o tempo limite da consulta de memória para que um serviço de memória local lento não trave cada turno do chat.
- Corrigida a Iniciativa propondo repetidamente tarefas que não podiam avançar.
- Preservado o fluxo roteado quando a atualização da thread de Desenvolvimento correspondente falhava.
