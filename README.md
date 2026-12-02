# Command line environment for general development

### profile
An all purpose setup for bash to use across my machines.  

Use vim clone recursive as this repository contains submodules
` git clone --recursive <path-to-this>`

Setup:  
Move profile and configuration scripts to your home directory.  
`cp .bashrc ~` (for UNIX based shell) or `cp .bash_profile ~` (for MAC shell or other terminal emulators)   
`cp .bash_aliases ~`  
`cp .vimrc ~`  

`dus` lists visible files and folders in the current directory by size, largest first. If you have `eza` installed, `ls` uses it and `la` shows a detailed listing including hidden files.

### TMUX

Install tmux and its plugin manager. From the root of this repo on a new Mac, run

```sh
brew install tmux
git clone https://github.com/tmux-plugins/tpm ~/.tmux/plugins/tpm
cp macos/tmux.conf ~/.tmux.conf
```

Start tmux, press Ctrl+Space, release it, then press Shift+I to install the plugins. Press Ctrl+Space followed by `r` to reload the config. The Mac setup includes mouse support, copying to the system clipboard, and plugins for saving and restoring sessions.

On Linux, use the same plugin manager and copy `.tmux.conf` to your home directory. The Linux prefix is Ctrl+B.

### VIM 
Setup:  
 Install gvim as the system clipboard and other features depend on it.
 Clone this repo. Move files to the home directory.  
 ` git clone https://github.com/VundleVim/Vundle.vim.git ~/.vim/bundle/Vundle.vim  `   
 Install plugins: -Launch vim and run :PluginInstall  
                  -To install from command line: vim +PluginInstall +qall  

#### Code autocompletion with Kite
` bash -c "$(wget -q -O - https://linux.kite.com/dls/linux/current)" `   

#### git 
###### default editor (VIM)
` git config --global core.editor "vim" `  
###### autocomplete (if not pre-installed)
Use this for Arch based distributions  
`curl https://raw.githubusercontent.com/git/git/master/contrib/completion/git-completion.bash -o ~/.git-completion.bash`
