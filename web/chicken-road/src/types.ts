export interface Position {
  x: number;
  y: number;
}

export type LaneType = 'GRASS' | 'ROAD' | 'WATER';

export interface LaneData {
  id: number;
  type: LaneType;
  y: number;
  speed: number; // 0 for grass, positive for right, negative for left
  color: string;
  obstacles: ObstacleData[];
}

export interface ObstacleData {
  id: number;
  x: number;
  width: number;
  type: string; // 'car', 'truck', 'log'
}

export type GameState = 'START' | 'PLAYING' | 'GAME_OVER';
