from comprpg_classes import Player, Game
from comprpg_data import all_characters, all_items
from ast import literal_eval

def load_comprpg_game(filename):
    with open(filename, 'r') as gamefile:
        first_line = next(gamefile).strip()
        if first_line == 'comprpg save file':
            next(gamefile)
            turn = int(next(gamefile).strip('turn: '))  # turn number only
            next(gamefile)
            
            players = []  # store multiple player data
            
            number_players = 2
            for i in range(number_players):
                player_id = int(next(gamefile).strip('player: '))
                money = int(next(gamefile).strip('money: '))
                electricity = int(next(gamefile).strip('electricity: '))
                n_active = int(next(gamefile).strip('n_active: '))
                active_char = literal_eval(
                                           next(gamefile).strip(
                                               'active_characters: '))
                try:
                    items = literal_eval(next(gamefile).strip('items: '))
                except ValueError:
                    items = []

                next(gamefile)  # line of 'characters: '

                # list of dictionaries of active characters
                char_list = []
                char_attributes = 5
                for character_num in range(char_attributes):
                    char_dict = {}
                    char_dict['name'] = next(gamefile
                                             ).strip().replace('name: ', '')
                    char_dict['health'] = int(next(gamefile
                                                   ).strip().strip('health: ')
                                              )
                    char_dict['defence'] = int(next(gamefile
                                                    ).strip().strip(
                                                                    'defence: '
                                                                    )
                                               )
                    char_dict['effects'] = literal_eval(
                                                        next(gamefile
                                                             ).strip().strip(
                                                            'effects: ')
                                                        )
                    char_dict['defeated'] = bool(
                                                 'True' in next(gamefile
                                                                ).strip()
                                                 )
                    char_list.append(char_dict)

                # creating player object
                player_object = Player(
                                       player_id, char_list, money, 
                                       electricity, active_char, items, 
                                       n_active)
                players.append(player_object)
                next(gamefile)

            next(gamefile)  # history
            history = []
            for lines in gamefile:
                action = literal_eval(lines.strip())
                history.append(action)
                
            my_game = Game(players, turn, history)
            return my_game
        
        
